"""Identify and evaluate the E07.3 fuel plant on recorded drives.

Session -> samples -> steady regions -> (identification | held-out evaluation),
plus the ground-truth check of the ECM's pulse chain. The physics is
:mod:`src.analysis.fuel_plant`; the ECM arithmetic is
:mod:`src.analysis.injector_pulse`. Rules this module enforces rather than
documents:

* **One anchor per injector-pulse read** (``did:ECM_INJECTOR_PULSE_1``, the
  actuator command). Fast channels (rpm, MAF, lambda) are paired one-to-one
  on the acquisition clock with :func:`src.signals.pairing.match_ordered`;
  slow environment channels are taken as-of within a declared age; nothing is
  averaged across signals. Lambda is paired at ``anchor + delay`` with B06's
  frozen delay, and at both bracket ends for the sensitivity.
* **The target is a label, never an input.** The reference phi only decides
  the regime (closed loop / enrichment); it is not a column the plant reads.
* **Split first.** :func:`identify` refuses a held-out recording;
  :func:`evaluate` refuses one that is not held out, one the baseline was
  fitted on, one that informed any of B06's constants, one already scored
  under another baseline (``spent_held_out``), an unfrozen baseline, and a
  physical drive with recordings on both sides of the split (``leaked_drive``).
* **Every ineligible sample says why** (``state``), so an empty result names
  its kind: ``missing_input`` is not ``transient``.
* **Regions are the unit of uncertainty.** Samples inside one steady stretch
  are correlated, so bootstrap intervals resample regions.
* **A revised plant's MAP refuses, never caps.** For a
  ``speed_density_refusing`` plant, a read whose steady MAP at the fitted
  VE(rpm) would exceed ambient is ``manifold_above_ambient`` (outside the
  fitted rpm range: ``outside_ve_fit``), named and not scored
  (:func:`apply_manifold_refusals`). VE(rpm) itself is fitted on
  identification drives only (:func:`identify_ve`).
* **Two versions are compared per sample, never by their aggregates, and
  never on fresh evidence.** :func:`compare_versions` scores every frozen
  version on the identical samples and reports the paired per-sample change;
  it returns no verdict, spends nothing, and refuses a recording that is
  neither in-sample nor already spent (looking would spend it).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from numpy.typing import ArrayLike

from src.analysis.channels import read_channels
from src.analysis.engine_dynamics import breathing_samples
from src.analysis.fuel_plant import (
    LUMPED_SCALE,
    MAP_ABOVE_AMBIENT,
    MAP_OUTSIDE_VE_FIT,
    PURGE_FRACTION_PARAMETER,
    REFUSING_MODELS,
    B06Rules,
    FloatArray,
    FuelPlantProfile,
    FuelPlantRefusalError,
    PlantInputs,
    PulseChain,
    ResolvedParameters,
    VeCurve,
    bootstrap_median,
    check_hardware_period,
    predict,
    refuse_spent_elsewhere,
    resolve_parameters,
    sensitivity_cases,
)
from src.analysis.injector_pulse import (
    INJECTOR_TABLES,
    MINIMUM_PULSE_TABLE,
    PHI_Q14,
    PULSE_COUNT_MS,
    SHORT_PULSE_TABLES,
    PulseChainCalibration,
    ShortPulseCalibration,
    dead_time_counts,
    predict_pulse,
    rom_word,
    short_pulse_from_image,
    short_pulse_linearize,
    trim_word,
    vb_counts_from_volts,
)
from src.analysis.rom_map import DTYPE_BYTES, RomMap
from src.preprocessing.drives import physical_drives
from src.session import is_synthetic_session
from src.signals.bins import cell_codes, cell_names
from src.signals.pairing import PairingPolicy, match_ordered
from src.signals.series import (
    Series,
    held_value,
    nearest_value,
    pair_series,
    series_of,
    steady_over_window,
    window_median,
)

#: Every state a pulse read can be in, first failing check wins.
STATES: tuple[str, ...] = (
    "not_co_observed",
    "missing_input",
    "cold",
    "fuel_cut",
    "lambda_rail",
    "post_fuel_cut",
    "transient",
    # A plant with a purge input (fuel-mv-4): purge commanded on within the
    # holdoff, where the vapour fuel is not known (kappa unidentified).
    "purging",
    "short_pulse",
    # Set after the prediction, on otherwise eligible reads, by a plant whose
    # MAP refuses (apply_manifold_refusals); a capping plant never sets them.
    MAP_OUTSIDE_VE_FIT,
    MAP_ABOVE_AMBIENT,
    "eligible",
)
#: The columns every plant sample needs; a read missing any is ``missing_input``.
PLANT_SAMPLE_INPUTS: tuple[str, ...] = (
    "rpm",
    "maf_gps",
    "lambda_obs",
    "baro_kpa",
    "iat_c",
    "coolant_c",
    "ecu_dead_time_ms",
)
#: The fast partners: a pulse read with none of them is ``not_co_observed``.
CO_OBSERVED_INPUTS: tuple[str, ...] = ("rpm", "maf_gps", "lambda_obs")
#: MAF bands for coverage, g/s.
MAF_BANDS: tuple[float, ...] = (0.0, 5.0, 10.0, 20.0, 40.0, 80.0, math.inf)


def _maf_band_labels(maf: FloatArray) -> np.ndarray:
    """Each sample's ``MAF_BANDS`` label under the one bin rule (R24.6), for the
    coverage and comparison tables: ``[lo, hi)``, the last ``[80.0, inf]``.

    ``None`` where a read has no band (non-finite or below 0 g/s); pandas'
    ``groupby`` leaves those out, as it left out ``pd.cut``'s NaN before.
    """
    codes = cell_codes(maf, MAF_BANDS, out_of_range="drop")
    names = np.asarray(cell_names(MAF_BANDS), dtype=object)
    labels: np.ndarray = names[codes]
    labels[codes < 0] = None
    return labels


def _last_event_before(events: FloatArray, at: FloatArray) -> FloatArray:
    """Seconds since the most recent event at or before each time (inf if none)."""
    if not len(events):
        return np.full(len(at), np.inf)
    ev = np.sort(events)
    i = np.searchsorted(ev, at, side="right") - 1
    out = np.full(len(at), np.inf)
    ok = i >= 0
    out[ok] = at[ok] - ev[i[ok]]
    return out


def _specs(profile: FuelPlantProfile) -> list[str]:
    return list(profile.channel_roles())


def _paired_times(anchor: FloatArray, series: Series, tolerance_s: float) -> FloatArray:
    """The acquisition time of the read :func:`~src.signals.series.pair_series`
    pairs with each anchor (the same one-to-one match); NaN where unmatched."""
    out = np.full(len(anchor), np.nan)
    if series.empty or not len(anchor):
        return out
    matched = match_ordered(
        anchor, series.times, PairingPolicy.within(f"{tolerance_s}s", reference="a")
    )
    out[matched.index_a] = series.times[matched.index_b]
    return out


def _steady_between(
    series: Series,
    start: FloatArray,
    end: FloatArray,
    *,
    centre: FloatArray,
    max_span: float,
    min_reads: int,
) -> np.ndarray:
    """:func:`~src.signals.series.steady_over_window` over ``[start, end]`` per
    anchor (both ends included): the range relative to ``centre`` within
    ``max_span``, and at least ``min_reads`` reads."""
    lo = np.searchsorted(series.times, start, side="left")
    hi = np.searchsorted(series.times, end, side="right")
    mn = np.full(len(start), np.nan)
    mx = np.full(len(start), np.nan)
    for k, (a, b) in enumerate(zip(lo, hi, strict=True)):
        if b > a:
            mn[k] = series.values[a:b].min()
            mx[k] = series.values[a:b].max()
    with np.errstate(divide="ignore", invalid="ignore"):
        steady = (mx - mn) / centre <= max_span
    return np.asarray(steady & (hi - lo >= min_reads), dtype=bool)


def build_samples(
    session: Path | pd.DataFrame,
    profile: FuelPlantProfile,
    delay: B06Rules,
    *,
    name: str | None = None,
) -> pd.DataFrame:
    """One row per bank-1 pulse read, every input paired, every state named.

    ``session`` is a session directory or a frame of its raw reads (a bounded
    window); a frame carries no directory name, so it must be given ``name``."""
    if name is None:
        if not isinstance(session, Path):
            raise ValueError("build_samples: a frame of reads needs its session name")
        name = session.name
    long = read_channels(session, _specs(profile), acquired_time=True)
    s, rule, chain = profile.specs, profile.steady, profile.pulse_chain
    pulse = series_of(long, s.pulse)
    t = pulse.times
    frame = pd.DataFrame({"session": name, "t": t, "pulse_ms": pulse.values})
    if not len(t):
        return frame
    counts = np.rint(pulse.values / PULSE_COUNT_MS)
    rpm_s, maf_s, lam_s = (
        series_of(long, s.rpm),
        series_of(long, s.maf),
        series_of(long, s.lambda_observed),
    )
    frame["rpm"] = pair_series(t, rpm_s, rule.pair_tolerance_s)
    frame["maf_gps"] = pair_series(t, maf_s, rule.pair_tolerance_s)
    for col, d in (
        ("lambda_obs", delay.seconds),
        ("lambda_obs_lo", delay.bracket[0]),
        ("lambda_obs_hi", delay.bracket[1]),
    ):
        frame[col] = pair_series(t + d, lam_s, rule.pair_tolerance_s)
    frame["baro_kpa"] = nearest_value(series_of(long, s.baro), t, rule.slow_max_age_s)
    frame["iat_c"] = nearest_value(series_of(long, s.intake_temp), t, rule.slow_max_age_s)
    frame["coolant_c"] = nearest_value(series_of(long, s.coolant), t, rule.slow_max_age_s)
    frame["vb_v"] = nearest_value(series_of(long, s.battery_voltage), t, rule.battery_max_age_s)
    rail = series_of(long, s.rail_pressure)
    frame["rail_kpa"] = window_median(rail, t, rule.rail_window_s)
    # ECU-side reads, for the pulse-chain check only.
    bfs = series_of(long, s.bfs)
    frame["bfs"] = pair_series(t, bfs, rule.ecu_pair_tolerance_s)
    frame["bfs_before"] = nearest_value(
        bfs, t - chain.check_bfs_lag_s, rule.ecu_pair_tolerance_s * 2
    )
    frame["stft_pct"] = nearest_value(series_of(long, s.stft), t, rule.pair_tolerance_s * 2)
    frame["ltft_pct"] = nearest_value(series_of(long, s.ltft), t, rule.slow_max_age_s)
    phi = held_value(series_of(long, s.reference_phi), t, rule.reference_phi_max_age_s)
    frame["reference_phi"] = phi
    cut_ref = nearest_value(series_of(long, s.fuel_cut_reference), t, rule.ecu_pair_tolerance_s * 3)

    # The ECM's dead time: from PID 0x42 where logged, else from this
    # session's own fuel-cut pulse reads (in cut the word *is* Ts).
    ts_vb = hardware_dead_time_counts(
        chain, vb_counts_from_volts(np.nan_to_num(frame["vb_v"].to_numpy(), nan=0.0))
    ).astype(float)
    cut_reads = counts[cut_ref == 0]
    ts_cut = float(np.median(cut_reads)) if len(cut_reads) else math.nan
    has_vb = np.isfinite(frame["vb_v"].to_numpy())
    # Fuel-cut *events* (the holdoff below) may use the cut-read fallback in
    # every version; only the plant's own Ts follows ``dead_time_from``.
    ts_events = np.where(has_vb, ts_vb, ts_cut)
    if profile.dead_time_from == "voltage":
        # PID 0x42 only (fuel-mv-4): no Ts from fuel-cut reads; a read without
        # a battery voltage has no dead time and is missing_input.
        frame["ecu_dead_time_counts"] = np.where(has_vb, ts_vb, np.nan)
        frame["dead_time_source"] = np.where(has_vb, "battery_voltage", "none")
    else:
        frame["ecu_dead_time_counts"] = ts_events
        frame["dead_time_source"] = np.where(
            has_vb, "battery_voltage", "fuel_cut_reads" if len(cut_reads) else "none"
        )
    frame["ecu_dead_time_ms"] = frame["ecu_dead_time_counts"] * PULSE_COUNT_MS
    frame["fuel_cut_reads"] = len(cut_reads)

    regime = np.full(len(t), "unknown", dtype=object)
    band = delay.closed_loop_band
    regime[np.abs(phi - 1.0) <= band] = "closed_loop"
    regime[phi > 1.0 + band] = "enrichment"
    regime[phi < 1.0 - band] = "lean_target"
    frame["regime"] = regime

    # Fuel-cut events: a pulse word at the dead time, or lambda on its rail.
    lam_all = lam_s.values
    cut_pulse = counts - ts_events <= rule.fuel_cut_margin_counts
    events = np.concatenate([t[cut_pulse], lam_s.times[lam_all >= rule.lambda_rail]])
    since_cut = _last_event_before(events, t + delay.bracket[1])
    holdoff = np.where(
        regime == "enrichment", delay.holdoff_enrichment_s, delay.holdoff_closed_loop_s
    )

    if rule.window_spans_partners:
        # The window runs through the partners' own times (E07.3's pairing
        # leak): a MAF read taken after the pulse, from a launch, is then
        # inside the span it is judged by. Lambda counts at the fuel instant
        # it reports (its read time less the delay).
        partners = np.column_stack(
            [
                t,
                _paired_times(t, rpm_s, rule.pair_tolerance_s),
                _paired_times(t, maf_s, rule.pair_tolerance_s),
                _paired_times(t + delay.seconds, lam_s, rule.pair_tolerance_s) - delay.seconds,
            ]
        )
        start, end = t - rule.window_s, np.nanmax(partners, axis=1)
        frame["window_end_s"] = end - t
        steady = (
            _steady_between(
                rpm_s,
                start,
                end,
                centre=frame["rpm"].to_numpy(),
                max_span=rule.rpm_span,
                min_reads=rule.min_rpm_reads,
            )
            & _steady_between(
                maf_s,
                start,
                end,
                centre=frame["maf_gps"].to_numpy(),
                max_span=rule.maf_span,
                min_reads=rule.min_maf_reads,
            )
            & _steady_between(
                pulse,
                start,
                end,
                centre=pulse.values,
                max_span=rule.pulse_span,
                min_reads=rule.min_pulse_reads,
            )
        )
    else:
        steady = (
            steady_over_window(
                rpm_s,
                t,
                window_s=rule.window_s,
                centre=frame["rpm"].to_numpy(),
                max_span=rule.rpm_span,
                min_reads=rule.min_rpm_reads,
            )
            & steady_over_window(
                maf_s,
                t,
                window_s=rule.window_s,
                centre=frame["maf_gps"].to_numpy(),
                max_span=rule.maf_span,
                min_reads=rule.min_maf_reads,
            )
            & steady_over_window(
                pulse,
                t,
                window_s=rule.window_s,
                centre=pulse.values,
                max_span=rule.pulse_span,
                min_reads=rule.min_pulse_reads,
            )
        )
    effective = pulse.values - frame["ecu_dead_time_ms"].to_numpy()
    short = effective < rule.min_effective_pulse_ms
    if chain.short_pulse is not None:
        # The decoded short-pulse term (F01.4) lengthens a short DID word: the
        # ECM commanded more than the plant would meter, so the read is short.
        words = np.clip(np.nan_to_num(counts, nan=0.0), 0, 0xFFFF)
        cal = ShortPulseCalibration(*(w.value for w in chain.short_pulse))
        short = short | (short_pulse_linearize(words, cal) != words)
    purging = np.zeros(len(t), dtype=bool)
    needed = list(PLANT_SAMPLE_INPUTS)
    if profile.purge is not None:
        pg = profile.purge
        cmd = series_of(long, pg.command_spec)
        frame["purge_cmd"] = nearest_value(cmd, t, pg.command_max_age_s)
        on = cmd.times[np.isfinite(cmd.values) & (cmd.values != 0)]
        # Purge read non-zero anywhere from off_holdoff_s before the read
        # through its lambda partner's latest time.
        since_on = _last_event_before(on, t + delay.bracket[1])
        purging = since_on <= pg.off_holdoff_s + delay.bracket[1]
        alpha = nearest_value(series_of(long, pg.fuel_factor_spec), t, rule.ecu_pair_tolerance_s)
        frame["purge_alpha_logged"] = np.isfinite(alpha)
        # Purge off: the firmware holds alpha at 1, so the vapour factor is 1.
        frame["purge_alpha"] = np.where(purging, alpha, 1.0)
        frame["purging"] = purging
        needed.append("purge_cmd")
    missing = ~np.all(np.isfinite(frame[needed].to_numpy(dtype=float)), axis=1)
    lam = frame["lambda_obs"].to_numpy()
    lam_edges = np.fmax(frame["lambda_obs_lo"].to_numpy(), frame["lambda_obs_hi"].to_numpy())
    state = np.full(len(t), "eligible", dtype=object)
    checks: list[tuple[str, np.ndarray]] = [
        ("short_pulse", short),
        ("purging", purging),
        ("transient", ~steady),
        ("post_fuel_cut", since_cut < holdoff),
        ("lambda_rail", (lam >= rule.lambda_rail) | (lam_edges >= rule.lambda_rail)),
        ("fuel_cut", cut_pulse),
        ("cold", frame["coolant_c"].to_numpy() < rule.min_coolant_c),
        ("missing_input", missing),
        # Pulse read with no rpm, MAF or lambda partner at all: the profile
        # polled Mode 22 and Mode 01 apart (session 0xC0), not a gap in one input.
        (
            "not_co_observed",
            ~np.isfinite(frame[list(CO_OBSERVED_INPUTS)].to_numpy(dtype=float)).any(axis=1),
        ),
    ]
    for name, mask in checks:  # last assignment wins, so STATES order is precedence
        state[np.asarray(mask, dtype=bool)] = name
    frame["state"] = state
    frame["steady_window"] = steady
    frame["fuelled"] = ~cut_pulse & (effective >= rule.min_effective_pulse_ms)
    frame["rail_measured"] = np.isfinite(frame["rail_kpa"].to_numpy())
    return _regions(frame, rule.region_gap_s)


def _regions(frame: pd.DataFrame, gap_s: float) -> pd.DataFrame:
    """Number consecutive eligible reads (same regime, gaps <= ``gap_s``)."""
    region = np.full(len(frame), -1)
    current, last_t, last_regime = -1, -math.inf, None
    for k, (st, tt, rg) in enumerate(zip(frame["state"], frame["t"], frame["regime"], strict=True)):
        if st != "eligible":
            continue
        if tt - last_t > gap_s or rg != last_regime:
            current += 1
        region[k], last_t, last_regime = current, tt, rg
    frame = frame.copy()
    frame["region"] = region
    frame["region_id"] = [
        f"{s}#{r}" if r >= 0 else "" for s, r in zip(frame["session"], region, strict=True)
    ]
    return frame


def plant_inputs(frame: pd.DataFrame) -> PlantInputs:
    """The plant's inputs from a sample frame. The reference phi is not one."""

    def col(name: str) -> FloatArray:
        values: FloatArray = frame[name].to_numpy(dtype=float)
        return values

    return PlantInputs(
        pulse_ms=col("pulse_ms"),
        ecu_dead_time_ms=col("ecu_dead_time_ms"),
        rpm=col("rpm"),
        maf_gps=col("maf_gps"),
        baro_kpa=col("baro_kpa"),
        iat_c=col("iat_c"),
        rail_kpa=col("rail_kpa"),
        purge_alpha=col("purge_alpha") if "purge_alpha" in frame else None,
    )


# -- identification ------------------------------------------------------------------


def _refuse_sessions(names: Iterable[str], refused: Iterable[str], reason: str, why: str) -> None:
    bad = sorted(set(names) & set(refused))
    if bad:
        raise FuelPlantRefusalError(reason, f"{bad}: {why}")


def check_origin(sessions: Iterable[str], profile: FuelPlantProfile) -> None:
    """Simulator output never identifies or scores a real plant, and a labelled
    synthetic plant never claims a recording: ``synthetic_as_observed`` /
    ``synthetic_plant_on_recording``."""
    names = sorted(set(sessions))
    synthetic = [n for n in names if is_synthetic_session(n)]
    recorded = [n for n in names if not is_synthetic_session(n)]
    if not profile.synthetic and synthetic:
        raise FuelPlantRefusalError(
            "synthetic_as_observed",
            f"{synthetic} are simulator output: a synthetic trace is never plant evidence",
        )
    if profile.synthetic and recorded:
        raise FuelPlantRefusalError(
            "synthetic_plant_on_recording",
            f"a labelled synthetic plant is identified and scored on _sim-* traces only, "
            f"not {recorded}",
        )


def check_drive_independence(profile: FuelPlantProfile, sessions_root: Path) -> list[Any]:
    """Refuse a physical drive with recordings on both sides of the split.

    Grouped by :func:`src.preprocessing.drives.physical_drives` over every
    split recording under ``sessions_root`` (siblings bridge, as everywhere);
    a recording that is not on disk is placed at its name's start time.
    """
    split = profile.split
    names = [*split.identification, *split.held_out]
    drives = physical_drives([sessions_root / n for n in names])
    for drive in drives:
        ident = sorted(set(drive.sessions) & set(split.identification))
        held = sorted(set(drive.sessions) & set(split.held_out))
        if ident and held:
            raise FuelPlantRefusalError(
                "leaked_drive",
                f"{drive.drive_id} holds identification {ident} and held-out {held}",
            )
    return drives


def apply_manifold_refusals(
    frame: pd.DataFrame, profile: FuelPlantProfile, params: ResolvedParameters
) -> pd.DataFrame:
    """Name the eligible reads a refusing plant's MAP refuses.

    A ``speed_density_capped`` plant returns the frame unchanged (its MAP
    never refuses), so fuel-mv-1's samples are bit-identical. Otherwise each
    eligible read whose MAP is refused takes the refusal as its state; regions
    keep their ids (a refused read drops out of its region)."""
    if params.manifold_model not in REFUSING_MODELS or not len(frame):
        return frame
    eligible = (frame["state"] == "eligible").to_numpy()
    if not eligible.any():
        return frame
    out = predict(plant_inputs(frame[eligible]), params, profile.geometry)
    assert out.manifold_refusal is not None
    state = frame["state"].to_numpy(dtype=object).copy()
    idx = np.flatnonzero(eligible)
    refused = out.manifold_refusal != ""
    state[idx[refused]] = out.manifold_refusal[refused]
    frame = frame.copy()
    frame["state"] = state
    return frame


def ve_samples(session: Path, profile: FuelPlantProfile) -> pd.DataFrame:
    """Per MAF read, the charge fraction (``engine_dynamics.breathing_samples``:
    rpm paired one-to-one on the acquisition clock, baro and IAT as-of) and
    whether the read is steady under the plant's own rule (rpm and MAF spans
    over the preceding ``window_s``, with the minimum read counts)."""
    out = breathing_samples(session, profile)
    rule = profile.steady
    t = out["t"].to_numpy(dtype=float)
    rpm = out["rpm"].to_numpy(dtype=float)
    ok = np.isfinite(rpm)
    maf = Series(t, out["maf_gps"].to_numpy(dtype=float))
    out["steady"] = steady_over_window(
        Series(t[ok], rpm[ok]),
        t,
        window_s=rule.window_s,
        centre=rpm,
        max_span=rule.rpm_span,
        min_reads=rule.min_rpm_reads,
    ) & steady_over_window(
        maf,
        t,
        window_s=rule.window_s,
        centre=maf.values,
        max_span=rule.maf_span,
        min_reads=rule.min_maf_reads,
    )
    return out


def identify_ve(samples: pd.DataFrame, profile: FuelPlantProfile) -> dict[str, Any]:
    """Fit VE(rpm) on identification drives: per declared rpm band, an upper
    envelope of the steady warm charge fraction
    (:class:`~src.analysis.fuel_plant.VeCurve`).

    On a naturally aspirated engine ``charge fraction = VE x p_m / p_ambient
    <= VE`` on every read, so the envelope is the smallest VE consistent with
    the identification drives, and VE itself where they reached full
    breathing. It is identified from MAF, rpm, baro and IAT alone: a MAF bias
    is a VE bias here, and nothing measures VE independently. Refuses any
    recording outside ``split.identification``, and a band whose steady
    charge fraction exceeds 1 (the airflow boundary is wrong there).

    The rule's ``form`` picks the envelope (:class:`~src.analysis.fuel_plant.
    VeFitRule`). ``rpm_quantile``: the declared quantile of the band's reads
    above the working VE, the band refused (``bands[...]["refused"]``, with
    its count) below ``min_reads`` of them; ``n_reads`` is that count.
    ``rpm_envelope``: the band maximum, which only reproduces a frozen curve
    (its bias grows with the count, M01.16).
    """
    rule = profile.volumetric_efficiency
    if rule is None:
        raise FuelPlantRefusalError(
            "no_ve_fit", f"{profile.plant_version} runs one working VE; nothing to fit"
        )
    sessions = set(samples["session"])
    check_origin(sessions, profile)
    outside = sorted(sessions - set(profile.split.identification))
    if outside:
        raise FuelPlantRefusalError(
            "not_identification", f"{outside} are not declared identification recordings"
        )
    floor = profile.registry.get("manifold_pressure").working_assumption
    assert floor is not None
    edges = np.asarray(rule.rpm_edges, dtype=float)
    rpm = samples["rpm"].to_numpy(dtype=float)
    cf = samples["charge_fraction"].to_numpy(dtype=float)
    used = (
        samples["steady"].to_numpy(dtype=bool)
        & np.isfinite(cf)
        & (samples["coolant_c"].to_numpy(dtype=float) >= profile.steady.min_coolant_c)
        & (rpm >= edges[0])
        & (rpm <= edges[-1])
    )
    band = np.clip(np.searchsorted(edges, rpm, side="right") - 1, 0, len(edges) - 2)
    envelope: list[float | None] = []
    n_reads: list[int] = []
    bands: dict[str, dict[str, Any]] = {}
    for k in range(len(edges) - 1):
        label = f"{edges[k]:g}-{edges[k + 1]:g}"
        values = cf[used & (band == k)]
        top = float(values.max()) if len(values) else math.nan
        if len(values) and top > 1.0:
            raise FuelPlantRefusalError(
                "charge_fraction_above_one",
                f"rpm {label}: {int((values > 1.0).sum())} steady reads "
                "fill more than the displacement at ambient; the airflow boundary is wrong there",
            )
        if rule.form == "rpm_envelope":
            fit_on, estimate = values, top
        else:
            assert rule.quantile is not None  # VeFitRule requires it for rpm_quantile
            fit_on = values[values > floor.value]
            # Hyndman-Fan type 9: about mean-unbiased for normal read noise, so
            # a 20-read band and an 805-read band carry the same bias (the
            # default linear rule reads ~0.2 sd low at 20 reads).
            estimate = (
                float(np.quantile(fit_on, rule.quantile, method="normal_unbiased"))
                if len(fit_on)
                else math.nan
            )
        n_reads.append(len(fit_on))
        fitted = len(fit_on) >= rule.min_reads
        envelope.append(estimate if fitted else None)
        row: dict[str, Any] = {
            "n": len(values),
            "envelope": estimate if fitted else None,
            "p99": float(np.quantile(values, 0.99)) if len(values) else None,
            "above_floor": int((values > floor.value).sum()),
            "runs_at": max(estimate, floor.value) if fitted else floor.value,
        }
        if rule.form == "rpm_quantile":
            row["max"] = top if len(values) else None
            if not fitted:
                row["refused"] = (
                    f"below_min_reads: rpm {label} has {len(fit_on)} steady warm reads above "
                    f"the working VE {floor.value:g} ({len(values)} in all); the "
                    f"q{rule.quantile:g} envelope needs {rule.min_reads}, so the band runs "
                    "at the working VE"
                )
        bands[label] = row
    if not used.any():
        raise FuelPlantRefusalError("no_ve_reads", "no steady warm read to fit VE on")
    baro = samples["baro_kpa"].to_numpy(dtype=float)[used]
    iat = samples["iat_c"].to_numpy(dtype=float)[used]
    curve = VeCurve(
        rpm_edges=list(rule.rpm_edges),
        envelope=envelope,
        n_reads=n_reads,
        baro_kpa=(float(baro.min()), float(baro.max())),
        iat_c=(float(iat.min()), float(iat.max())),
    )
    return {
        "ve_curve": curve,
        "floor": floor.value,
        "bands": bands,
        "reads_used": int(used.sum()),
        "reads": len(samples),
        "sessions": sorted(sessions),
    }


def identify(
    frames: Sequence[pd.DataFrame],
    profile: FuelPlantProfile,
    delay: B06Rules,
    *,
    sessions_root: Path,
    ve_curve: VeCurve | None = None,
) -> dict[str, Any]:
    """Fit the lumped stoichiometric-air-per-open-ms scale on identification drives.

    Per sample the ratio ``lambda_pred(s=1) / lambda_obs`` *is* that sample's
    ``s``; the fit is the median of region medians, with a bootstrap over
    regions. Refuses any recording outside ``split.identification``. A
    ``speed_density_refusing`` plant is handed the VE(rpm) :func:`identify_ve`
    fitted on the same drives, and its MAP refusals are named first.
    """
    data = pd.concat([f for f in frames if len(f)], ignore_index=True)
    sessions = set(data["session"])
    check_origin(sessions, profile)
    outside = sorted(sessions - set(profile.split.identification))
    if outside:
        raise FuelPlantRefusalError(
            "not_identification", f"{outside} are not declared identification recordings"
        )
    check_drive_independence(profile, sessions_root)
    params = resolve_parameters(profile, delay, for_identification=True, ve_curve=ve_curve)
    data = apply_manifold_refusals(data, profile, params)
    eligible = data[data["state"] == "eligible"]
    out = predict(plant_inputs(eligible), params, profile.geometry)
    ratio = out.lambda_delivered / eligible["lambda_obs"].to_numpy(dtype=float)
    groups = [
        ratio[(eligible["region_id"] == r).to_numpy()] for r in eligible["region_id"].unique()
    ]
    acc = profile.acceptance
    value, lo, hi = bootstrap_median(
        groups, resamples=acc.bootstrap_resamples, level=acc.bootstrap_level, seed=acc.seed
    )
    lumped = profile.registry.get(LUMPED_SCALE)
    per_session = {
        name: float(np.median(ratio[(eligible["session"] == name).to_numpy()]))
        for name in sorted(set(eligible["session"]))
    }
    return {
        "parameter": LUMPED_SCALE,
        "value": value,
        "interval": (lo, hi),
        "n_samples": len(ratio),
        "n_regions": len(groups),
        "sample_p10": float(np.quantile(ratio, 0.1)) if len(ratio) else math.nan,
        "sample_p90": float(np.quantile(ratio, 0.9)) if len(ratio) else math.nan,
        "per_session_median": per_session,
        "prior": lumped.prior,
        "fit_over_prior": value / lumped.prior if lumped.prior else math.nan,
        "states": data["state"].value_counts().to_dict(),
        "sessions": sorted(sessions),
        # The plant at the fitted scale, scored on the drives it was fitted on.
        # In-sample: a miss here is the model's structure, not generalisation.
        "in_sample": _stats(
            100.0 * (ratio / value - 1.0), eligible["region_id"].to_numpy(), profile
        ),
        "in_sample_null_lambda_one": _stats(
            100.0 * (1.0 / eligible["lambda_obs"].to_numpy(dtype=float) - 1.0),
            eligible["region_id"].to_numpy(),
            profile,
        ),
        "in_sample_stft_residual": stft_residual_corr(
            100.0 * (ratio / value - 1.0), eligible["stft_pct"].to_numpy(dtype=float)
        ),
        "purge": purge_coverage(data, profile),
    }


# -- evaluation ----------------------------------------------------------------------


def stft_residual_corr(err: np.ndarray, stft_pct: np.ndarray) -> dict[str, Any]:
    """Pearson correlation of the per-read lambda error with the ECM's STFT
    paired to the same read (E09.11's second acceptance: E07.3's residual
    tracked the trim at corr -0.69). A diagnostic of structure, never a plant
    input: STFT is the controller's own estimate of the error. ``corr`` is NaN
    with fewer than 3 paired reads or no spread in either."""
    ok = np.isfinite(err) & np.isfinite(stft_pct)
    n = int(ok.sum())
    corr = math.nan
    if n >= 3 and np.std(err[ok]) > 0 and np.std(stft_pct[ok]) > 0:
        corr = float(np.corrcoef(err[ok], stft_pct[ok])[0, 1])
    return {"n": n, "corr": corr}


def purge_coverage(data: pd.DataFrame, profile: FuelPlantProfile) -> dict[str, Any]:
    """What the purge input left unscored, and why: purging reads (vapour
    unknown) and how many of them had the ECM's purge factor alpha logged. With
    none logged, kappa (the delivered fraction of the ECM's vapour estimate) is
    *never captured* on these recordings -- not a fit result; it runs under
    its bracket and moves no scored read (alpha is 1 on every one)."""
    if profile.purge is None:
        return {"declared": False}
    purging = data["purging"].to_numpy(dtype=bool)
    logged = data["purge_alpha_logged"].to_numpy(dtype=bool)
    alpha_reads = int((purging & logged).sum())
    return {
        "declared": True,
        "purging_reads": int(purging.sum()),
        "purging_reads_with_alpha": alpha_reads,
        "alpha_spec": profile.purge.fuel_factor_spec,
        PURGE_FRACTION_PARAMETER: (
            "never_captured: alpha was not logged on any purging read, so kappa x "
            "(1 - alpha) cannot be identified or scored here"
            if alpha_reads == 0
            else "unidentified: purging reads are not scored until kappa is identified"
        ),
    }


def eligible_regions(data: pd.DataFrame) -> dict[str, Any]:
    """Eligible reads and steady regions per recording, from the states alone
    (no lambda error is computed): what a held-out evaluation would score."""
    eligible = data[data["state"] == "eligible"]
    return {
        "reads": len(eligible),
        "regions": int(eligible["region_id"].nunique()),
        "per_session": {
            name: {
                "reads": int((eligible["session"] == name).sum()),
                "regions": int(eligible.loc[eligible["session"] == name, "region_id"].nunique()),
            }
            for name in sorted(set(data["session"]))
        },
        "states": {str(k): int(v) for k, v in data["state"].value_counts().items()},
    }


def _region_groups(values: np.ndarray, region_ids: np.ndarray) -> list[np.ndarray]:
    return [values[region_ids == r] for r in pd.unique(region_ids)]


def _stats(err: np.ndarray, regions: np.ndarray, profile: FuelPlantProfile) -> dict[str, Any]:
    acc = profile.acceptance
    groups = _region_groups(err, regions)
    med, lo, hi = bootstrap_median(
        groups, resamples=acc.bootstrap_resamples, level=acc.bootstrap_level, seed=acc.seed
    )
    region_medians = np.array([float(np.median(g)) for g in groups]) if groups else np.array([])
    return {
        "n_samples": len(err),
        "n_regions": len(groups),
        "median_pct": float(np.median(err)) if len(err) else math.nan,
        "p10_pct": float(np.quantile(err, 0.1)) if len(err) else math.nan,
        "p90_pct": float(np.quantile(err, 0.9)) if len(err) else math.nan,
        "abs_p90_pct": float(np.quantile(np.abs(err), 0.9)) if len(err) else math.nan,
        "region_median_of_medians_pct": med,
        "region_interval_pct": (lo, hi),
        "region_pass_fraction": (
            float(np.mean(np.abs(region_medians) <= acc.region_abs_pct))
            if len(region_medians)
            else math.nan
        ),
    }


def _errors(
    eligible: pd.DataFrame,
    profile: FuelPlantProfile,
    delay: B06Rules,
    overrides: Mapping[str, float] | None = None,
    lambda_column: str = "lambda_obs",
) -> np.ndarray:
    params = resolve_parameters(profile, delay, overrides=overrides)
    out = predict(plant_inputs(eligible), params, profile.geometry)
    err: np.ndarray = 100.0 * (
        out.lambda_delivered / eligible[lambda_column].to_numpy(dtype=float) - 1.0
    )
    return err


def held_out_coverage(
    frames: Sequence[pd.DataFrame], profile: FuelPlantProfile, delay: B06Rules
) -> dict[str, Any]:
    """What :func:`evaluate` would score, from the states alone: eligible reads
    and steady regions per held-out recording (after the frozen plant's MAP
    refusals), every other read by state, and the purge coverage. No lambda
    error is computed and nothing is spent, so it can run before the once-only
    evaluation. Refuses a recording that is not declared held out."""
    data = pd.concat([f for f in frames if len(f)], ignore_index=True)
    sessions = set(data["session"])
    check_origin(sessions, profile)
    outside = sorted(sessions - set(profile.split.held_out))
    if outside:
        raise FuelPlantRefusalError("not_held_out", f"{outside} are not declared held-out")
    data = apply_manifold_refusals(data, profile, resolve_parameters(profile, delay))
    covered = eligible_regions(data)
    return {
        "diagnostic": "states only: no lambda error computed, nothing spent",
        "plant_version": profile.plant_version,
        **covered,
        "min_regions": profile.acceptance.min_regions,
        "enough_regions": covered["regions"] >= profile.acceptance.min_regions,
        "purge": purge_coverage(data, profile),
    }


def evaluate(
    frames: Sequence[pd.DataFrame],
    profile: FuelPlantProfile,
    delay: B06Rules,
    *,
    sessions_root: Path,
    profile_dir: Path,
) -> dict[str, Any]:
    """Score the frozen plant on held-out steady regions against predeclared bounds.

    ``profile_dir`` is where the plant is declared: every plant version's
    spent ledger there is read (``fuel_plant.refuse_spent_elsewhere``), so a
    drive a sibling version spent is refused even for a profile built in
    memory. A plant with no declared held-out recording is refused by name
    (``held_out_pending``).

    Returns ``spent_records``: every recording scored, to be added to the
    profile's ``spent_held_out`` (the CLI does it). From then on the profile
    refuses to hold those recordings out for any other baseline or plant.
    """
    baseline = profile.baseline
    if baseline is None or not baseline.frozen:
        raise FuelPlantRefusalError(
            "baseline_not_frozen", "freeze the hardware parameter set before held-out evaluation"
        )
    if not profile.split.held_out:
        raise FuelPlantRefusalError(
            "held_out_pending",
            f"{profile.plant_version} declares no held-out recording: "
            f"{profile.split.held_out_pending}",
        )
    present = [f for f in frames if len(f)]
    if not present:
        raise FuelPlantRefusalError("no_samples", "no pulse read in any frame to score")
    data = pd.concat(present, ignore_index=True)
    sessions = set(data["session"])
    check_origin(sessions, profile)
    outside = sorted(sessions - set(profile.split.held_out))
    if outside:
        raise FuelPlantRefusalError("not_held_out", f"{outside} are not declared held-out")
    _refuse_sessions(sessions, baseline.fitted_on, "leaked_fit", "the baseline was fitted on them")
    _refuse_sessions(
        sessions, delay.informed_by, "leaked_b06", "they informed B06's delay or regime rules"
    )
    refuse_spent_elsewhere(profile_dir, profile, sorted(sessions))
    check_hardware_period(profile_dir, profile, sorted(sessions))
    sha = baseline.sha256()
    spent_elsewhere = sorted(
        name
        for name, rec in profile.spent().items()
        if name in sessions
        and (rec.baseline_sha256, rec.plant_version) != (sha, profile.plant_version)
    )
    if spent_elsewhere:
        raise FuelPlantRefusalError(
            "spent_held_out",
            f"{spent_elsewhere} were scored under another baseline or plant: not held-out evidence",
        )
    check_drive_independence(profile, sessions_root)

    params = resolve_parameters(profile, delay)
    data = apply_manifold_refusals(data, profile, params)
    acc = profile.acceptance
    coverage_now = eligible_regions(data)
    if coverage_now["regions"] < acc.min_regions:
        # Decided by the states alone, before any lambda error exists: a verdict
        # here could only be "fail on coverage", which says nothing about the
        # plant and would spend the recordings. Refused, nothing spent.
        raise FuelPlantRefusalError(
            "held_out_too_thin",
            f"{coverage_now['regions']} eligible steady regions ({coverage_now['reads']} reads) "
            f"on {sorted(sessions)}, below the declared min_regions {acc.min_regions}; "
            f"states {coverage_now['states']}",
        )
    eligible = data[data["state"] == "eligible"].reset_index(drop=True)
    out = predict(plant_inputs(eligible), params, profile.geometry)
    lam_obs = eligible["lambda_obs"].to_numpy(dtype=float)
    err = 100.0 * (out.lambda_delivered / lam_obs - 1.0)
    fuel_err = 100.0 * (lam_obs / out.lambda_delivered - 1.0)
    regions = eligible["region_id"].to_numpy()

    pooled = _stats(err, regions, profile)
    fuel = _stats(fuel_err, regions, profile)
    enrich_mask = (eligible["regime"] == "enrichment").to_numpy()
    enrichment = _stats(err[enrich_mask], regions[enrich_mask], profile)
    closed_mask = (eligible["regime"] == "closed_loop").to_numpy()
    closed = _stats(err[closed_mask], regions[closed_mask], profile)
    # Null model: predict lambda = 1 always. In closed loop the ECM holds the
    # sensor near 1, so a plant that only matches there has shown little.
    null = _stats(100.0 * (1.0 / lam_obs - 1.0), regions, profile)

    # Parameter uncertainty: the lumped scale's interval moves lambda as 1/s.
    s_val = baseline.values[LUMPED_SCALE]
    s_lo, s_hi = baseline.intervals[LUMPED_SCALE]
    parameter_band = (100.0 * (s_val / s_hi - 1.0), 100.0 * (s_val / s_lo - 1.0))

    sensitivity: dict[str, float] = {}
    for name, case in sensitivity_cases(profile, delay).items():
        if "lambda_observation_delay" in case:
            col = "lambda_obs_lo" if name.endswith("=lo") else "lambda_obs_hi"
            ok = np.isfinite(eligible[col].to_numpy(dtype=float))
            e = _errors(eligible[ok], profile, delay, lambda_column=col)
        else:
            e = _errors(eligible, profile, delay, overrides=case)
        # A refusing plant at a bracket end can refuse a read the working case
        # scored (its MAP crosses ambient there): the shift is over the rest.
        e = e[np.isfinite(e)]
        sensitivity[name] = float(np.median(e)) - pooled["median_pct"] if len(e) else math.nan

    fuelled = data[~data["state"].isin(["fuel_cut", "cold", "missing_input", "not_co_observed"])]
    maf_band = _maf_band_labels(eligible["maf_gps"].to_numpy(dtype=float))
    coverage = {
        "eligible_of_fuelled_warm": (
            float(len(eligible) / len(fuelled)) if len(fuelled) else math.nan
        ),
        "states": {k: int(v) for k, v in data["state"].value_counts().items()},
        "regions_by_regime": eligible.groupby("regime")["region_id"].nunique().to_dict(),
        "regions_by_maf_band": eligible.groupby(maf_band)["region_id"].nunique().to_dict(),
        "median_error_by_maf_band_pct": pd.Series(err)
        .groupby(maf_band)
        .agg(["size", "median"])
        .to_dict(orient="index"),
        "rail_measured_fraction": float(eligible["rail_measured"].mean()) if len(eligible) else 0.0,
        "dead_time_source": eligible["dead_time_source"].value_counts().to_dict(),
    }
    unresolved = list(params.effects)
    if not eligible["rail_measured"].all():
        unresolved.append(params.rail_effect)

    per_session = {
        name: _stats(
            err[(eligible["session"] == name).to_numpy()],
            regions[(eligible["session"] == name).to_numpy()],
            profile,
        )
        for name in sorted(set(eligible["session"]))
    }
    rail_split = {
        label: _stats(err[mask], regions[mask], profile)
        for label, mask in (
            ("rail_measured", eligible["rail_measured"].to_numpy(dtype=bool)),
            ("rail_assumed", ~eligible["rail_measured"].to_numpy(dtype=bool)),
        )
        if mask.any()
    }

    checks: dict[str, dict[str, Any]] = {}

    def check(name: str, value: float, bound: float, ok: bool | None) -> None:
        checks[name] = {"value": value, "bound": bound, "pass": ok}

    enough = pooled["n_regions"] >= acc.min_regions
    check("min_regions", pooled["n_regions"], acc.min_regions, enough)
    check(
        "pooled_median_abs_pct",
        abs(pooled["median_pct"]),
        acc.pooled_median_abs_pct,
        abs(pooled["median_pct"]) <= acc.pooled_median_abs_pct,
    )
    check(
        "sample_abs_p90_pct",
        pooled["abs_p90_pct"],
        acc.sample_abs_p90_pct,
        pooled["abs_p90_pct"] <= acc.sample_abs_p90_pct,
    )
    check(
        "region_pass_fraction",
        pooled["region_pass_fraction"],
        acc.region_pass_fraction,
        pooled["region_pass_fraction"] >= acc.region_pass_fraction,
    )
    if enrichment["n_regions"] >= acc.min_enrichment_regions:
        check(
            "enrichment_median_abs_pct",
            abs(enrichment["median_pct"]),
            acc.enrichment_median_abs_pct,
            abs(enrichment["median_pct"]) <= acc.enrichment_median_abs_pct,
        )
    else:
        # Not a pass: too little enrichment to judge says so by name.
        check("enrichment_median_abs_pct", math.nan, acc.enrichment_median_abs_pct, None)
    stft = stft_residual_corr(err, eligible["stft_pct"].to_numpy(dtype=float))
    if acc.stft_residual_abs_corr_max is not None:
        # A declared bound that cannot be evaluated (no paired STFT) is not met.
        check(
            "stft_residual_abs_corr",
            abs(stft["corr"]),
            acc.stft_residual_abs_corr_max,
            bool(abs(stft["corr"]) <= acc.stft_residual_abs_corr_max),
        )
    verdict = (
        "pass"
        if enough and all(c["pass"] for c in checks.values() if c["pass"] is not None)
        else "fail"
    )
    if verdict == "pass" and checks["enrichment_median_abs_pct"]["pass"] is None:
        verdict = "pass_closed_loop_only"
    return {
        "verdict": verdict,
        "checks": checks,
        "baseline_sha256": params.baseline_sha256,
        "plant_version": profile.plant_version,
        "lambda": pooled,
        "fuel": fuel,
        "closed_loop": closed,
        "enrichment": enrichment,
        "null_lambda_one": null,
        "stft_residual": stft,
        "purge": purge_coverage(data, profile),
        "per_session": per_session,
        "rail": rail_split,
        "parameter_band_pct": parameter_band,
        "sensitivity_median_shift_pct": sensitivity,
        "coverage": coverage,
        "unresolved_effects": sorted(set(unresolved)),
        "limitations": list(profile.limitations),
        "sessions": sorted(sessions),
        "spent_records": [
            {
                "recording": name,
                "baseline_id": baseline.id,
                "baseline_sha256": sha,
                "plant_version": profile.plant_version,
                "verdict": verdict,
            }
            for name in sorted(sessions)
        ],
    }


# -- comparing plant versions ---------------------------------------------------------


def compare_versions(
    frames: Sequence[pd.DataFrame], profiles: Sequence[FuelPlantProfile], delay: B06Rules
) -> dict[str, Any]:
    """Every frozen version's lambda error on the identical samples, per sample.

    A diagnostic, never a verdict: it returns no ``verdict`` and no spent
    records, so nothing here can qualify a plant. It refuses a recording that
    is neither in-sample for every version (in every baseline's ``fitted_on``)
    nor already spent by one of them: a never-scored drive is held-out
    evidence, and looking at it would spend it. Samples are built once (the
    versions must share their sample rules); a read any version refuses is
    counted by version and scored by none. The comparison is the per-sample
    change ``|err_b| - |err_a|`` against the first version, never two
    aggregates side by side.
    """
    if len(profiles) < 2:
        raise FuelPlantRefusalError("one_version", "a comparison needs two plant versions")
    first = profiles[0]
    for other in profiles[1:]:
        for name in ("geometry", "specs", "steady", "pulse_chain", "delay", "command_specs"):
            if getattr(other, name) != getattr(first, name):
                raise FuelPlantRefusalError(
                    "sample_rules_differ",
                    f"{other.plant_version} and {first.plant_version} differ in {name}: their "
                    "samples are not the same samples",
                )
        if other.hardware_configuration != first.hardware_configuration:
            raise FuelPlantRefusalError("hardware_mismatch", "one hardware configuration only")
    for p in profiles:
        if p.baseline is None or not p.baseline.frozen:
            raise FuelPlantRefusalError(
                "baseline_not_frozen", f"{p.plant_version}: freeze before comparing"
            )
    data = pd.concat([f for f in frames if len(f)], ignore_index=True)
    sessions = sorted(set(data["session"]))
    for p in profiles:
        check_origin(sessions, p)
    label: dict[str, str] = {}
    for name in sessions:
        fitted = [name in (p.baseline.fitted_on if p.baseline else ()) for p in profiles]
        if all(fitted):
            label[name] = "in_sample"
        elif not any(fitted) and any(name in p.spent() for p in profiles):
            label[name] = "spent_held_out"
        else:
            raise FuelPlantRefusalError(
                "unspent_recording",
                f"{name} is neither in-sample for every version nor already spent: a "
                "comparison on it would spend held-out evidence",
            )

    versions = [p.plant_version for p in profiles]
    states: dict[str, np.ndarray] = {}
    for p in profiles:
        params = resolve_parameters(p, delay)
        states[p.plant_version] = apply_manifold_refusals(data, p, params)["state"].to_numpy()
    base_eligible = (data["state"] == "eligible").to_numpy()
    common = base_eligible.copy()
    for st in states.values():
        common &= st == "eligible"
    refused = {
        v: {
            str(k): int(c)
            for k, c in pd.Series(st[base_eligible & (st != "eligible")]).value_counts().items()
        }
        for v, st in states.items()
    }
    rows = data[common].reset_index(drop=True)
    lam_obs = rows["lambda_obs"].to_numpy(dtype=float)
    errors: dict[str, np.ndarray] = {}
    for p in profiles:
        out = predict(plant_inputs(rows), resolve_parameters(p, delay), p.geometry)
        errors[p.plant_version] = 100.0 * (out.lambda_delivered / lam_obs - 1.0)
    regions = rows["region_id"].to_numpy()
    groups = rows["session"].map(label).to_numpy()
    maf_band = _maf_band_labels(rows["maf_gps"].to_numpy(dtype=float))

    def change_summary(change: np.ndarray) -> dict[str, Any]:
        return {
            "n": len(change),
            "median": float(np.median(change)) if len(change) else math.nan,
            "p10": float(np.quantile(change, 0.1)) if len(change) else math.nan,
            "p90": float(np.quantile(change, 0.9)) if len(change) else math.nan,
            "fraction_better": float(np.mean(change < 0)) if len(change) else math.nan,
            "fraction_worse": float(np.mean(change > 0)) if len(change) else math.nan,
        }

    def paired(mask: np.ndarray) -> dict[str, Any]:
        out: dict[str, Any] = {
            "versions": {v: _stats(errors[v][mask], regions[mask], first) for v in versions}
        }
        base = np.abs(errors[versions[0]][mask])
        bands = maf_band[mask]
        for v in versions[1:]:
            change = np.abs(errors[v][mask]) - base
            key = f"abs_error_change_{v}_minus_{versions[0]}_pct"
            out[key] = change_summary(change)
            # Per MAF band, still per sample: never two band medians side by side.
            out[f"{key}_by_maf_band"] = {
                str(b): change_summary(change[bands == b])
                for b in sorted({b for b in bands if b is not None})
            }
        return out

    result: dict[str, Any] = {
        "diagnostic": "not held-out evidence: no verdict, nothing spent",
        "versions": versions,
        "baselines": {
            p.plant_version: p.baseline.sha256() for p in profiles if p.baseline is not None
        },
        "sessions": label,
        "refused_by_version": refused,
        "common_samples": int(common.sum()),
    }
    for group in ("in_sample", "spent_held_out"):
        mask = groups == group
        if not mask.any():
            continue
        result[group] = paired(mask)
    return result


# -- the ECM's pulse chain: ground truth -------------------------------------------


def calibration_from_image(
    image: bytes, chain: PulseChain, rom_map: RomMap | None = None
) -> PulseChainCalibration:
    """Read the chain's calibration from a whole image.

    Without ``rom_map`` (a recorded drive scored against the plant that
    declares these words): every declared word must read its declared value,
    or ``calibration_mismatch`` (another program, or an image the plant's own
    dead time does not describe); the final pulse is then not read.

    With ``rom_map`` (the ROM-edit simulator and the twin, E09.9): the injector
    words and the short-pulse words are read by their rom_map ids
    (``injector_pulse.INJECTOR_TABLES``, ``SHORT_PULSE_TABLES``,
    ``MINIMUM_PULSE_TABLE``) and taken as they are, because an edited word is a
    ROM lever, not a different program.
    The map must place each declared word where the plant declares it
    (``calibration_unmapped`` otherwise), so the two cannot drift apart."""

    def word(cw: Any) -> int:
        raw = int.from_bytes(image[cw.address : cw.address + cw.width], "big")
        if raw != cw.value:
            raise FuelPlantRefusalError(
                "calibration_mismatch",
                f"0x{cw.address:X} reads {raw}, the profile declares {cw.value}: another program?",
            )
        return raw

    load_curve = tuple(image[chain.vacuum_load_curve : chain.vacuum_load_curve + 16])
    rpm_curve = tuple(image[chain.vacuum_rpm_curve : chain.vacuum_rpm_curve + 16])
    if rom_map is None:
        for short_word in chain.short_pulse or ():
            word(short_word)  # declared short-pulse words: refused on another program
        return PulseChainCalibration(
            dead_time_base=word(chain.dead_time_base),
            dead_time_slope=word(chain.dead_time_slope),
            dead_time_vref=chain.dead_time_vref,
            rail_reference=word(chain.rail_reference),
            flow_scaler=word(chain.flow_scaler),
            vacuum_load_curve=load_curve,
            vacuum_rpm_curve=rpm_curve,
            minimum_g=chain.minimum_g,
        )
    declared = {field: getattr(chain, field) for field in INJECTOR_TABLES}
    if chain.short_pulse is not None:
        declared |= dict(zip(SHORT_PULSE_TABLES, chain.short_pulse, strict=True))
    for name, cw in declared.items():
        table = rom_map.table(INJECTOR_TABLES.get(name, name))
        if (table.offset, DTYPE_BYTES[table.dtype], table.rows * table.cols) != (
            cw.address,
            cw.width,
            1,
        ):
            raise FuelPlantRefusalError(
                "calibration_unmapped",
                f"the plant declares {name} at 0x{cw.address:X} ({cw.width} bytes); the rom "
                f"map's {table.id} is not that one cell",
            )
    words = {field: rom_word(image, rom_map, tid) for field, tid in INJECTOR_TABLES.items()}
    return PulseChainCalibration(
        dead_time_base=words["dead_time_base"],
        dead_time_slope=words["dead_time_slope"],
        dead_time_vref=chain.dead_time_vref,
        rail_reference=words["rail_reference"],
        flow_scaler=words["flow_scaler"],
        vacuum_load_curve=load_curve,
        vacuum_rpm_curve=rpm_curve,
        minimum_g=rom_word(image, rom_map, MINIMUM_PULSE_TABLE),
        short_pulse=short_pulse_from_image(image, rom_map),
    )


def hardware_dead_time_counts(chain: PulseChain, vb_counts: ArrayLike) -> np.ndarray:
    """The plant's injector-latency reference ``Ts`` at ``vb_counts``: the
    ECM's dead-time formula on the words the plant *declares* (the program it
    was identified on), never an image's. A plant's injector belongs to its
    hardware configuration, so an edited dead-time word moves the ECU's pulse
    and not the injector the plant meters it through (E09.9). The one formula
    :func:`build_samples` and the simulator's plant stage share."""
    return dead_time_counts(
        vb_counts,
        base=chain.dead_time_base.value,
        slope=chain.dead_time_slope.value,
        vref=chain.dead_time_vref,
    )


def without_pressure_correction(cal: PulseChainCalibration) -> PulseChainCalibration:
    """Negative control: the chain with the ECM's rail-to-manifold correction
    removed (vacuum curves pinned so the estimated vacuum is ~0). The
    firmware session saw the ratio drift 0.97 -> 0.91 with vacuum this way; a
    known answer that this control also passed would prove nothing."""
    return replace(cal, vacuum_load_curve=(255,) * 16, vacuum_rpm_curve=(0,) * 16)


#: The inputs the pulse-chain check reads per pulse read, in the order a
#: missing one is named (``input_missing:<column>``).
PULSE_CHAIN_INPUTS: tuple[str, ...] = (
    "bfs",
    "bfs_before",
    "rpm",
    "reference_phi",
    "stft_pct",
    "baro_kpa",
    "iat_c",
    "ecu_dead_time_counts",
)


def pulse_chain_states(frame: pd.DataFrame, chain: PulseChain) -> np.ndarray:
    """Per pulse read of ``frame`` (:func:`build_samples`): ``eligible`` for the
    pulse-chain check, or the first reason it is not, in this order:
    ``input_missing:<column>`` (:data:`PULSE_CHAIN_INPUTS`), ``not_fuelled``,
    ``not_steady`` (the plant's rpm/MAF/pulse window), ``bfs_not_steady``
    (``chain.check_bfs_span`` over ``chain.check_bfs_lag_s``) and
    ``reference_phi_not_positive``. :func:`pulse_chain_ratios` scores exactly
    the ``eligible`` reads."""
    with np.errstate(divide="ignore", invalid="ignore"):
        bfs_steady = (frame["bfs"] - frame["bfs_before"]).abs() / frame["bfs"] <= (
            chain.check_bfs_span
        )
    state = np.full(len(frame), "eligible", dtype=object)
    checks: list[tuple[str, np.ndarray]] = [
        ("reference_phi_not_positive", ~np.asarray(frame["reference_phi"] > 0)),
        ("bfs_not_steady", ~np.asarray(bfs_steady)),
        ("not_steady", ~frame["steady_window"].astype(bool).to_numpy()),
        ("not_fuelled", ~frame["fuelled"].astype(bool).to_numpy()),
    ]
    checks += [
        (f"input_missing:{column}", ~np.isfinite(frame[column].to_numpy(dtype=float)))
        for column in reversed(PULSE_CHAIN_INPUTS)
    ]
    for name, mask in checks:  # last assignment wins: the docstring's order is precedence
        state[np.asarray(mask, dtype=bool)] = name
    return state


def pulse_chain_ratios(
    frame: pd.DataFrame, cal: PulseChainCalibration, chain: PulseChain
) -> pd.DataFrame:
    """``(DID - Ts) / (predicted - Ts)`` per steady, fuelled pulse read.

    Steady is the plant's rpm/MAF/pulse window plus the check's own BFS rule
    (``chain.check_bfs_span`` over ``chain.check_bfs_lag_s``), with BFS read
    within the ECU pairing tolerance and the phi word bracketed. Lambda is not
    needed: this checks the ECM's arithmetic, not the plant.
    """
    usable = frame[pulse_chain_states(frame, chain) == "eligible"].copy()
    if not len(usable):
        empty: pd.DataFrame = usable.assign(ratio=pd.Series(dtype=float))
        return empty
    vb = usable["vb_v"].to_numpy(dtype=float)
    pred = predict_pulse(
        bfs=usable["bfs"],
        phi_q14=usable["reference_phi"].to_numpy(dtype=float) * PHI_Q14,
        stft_word=trim_word(usable["stft_pct"]),
        ltft_word=trim_word(np.nan_to_num(usable["ltft_pct"].to_numpy(dtype=float))),
        vb_counts=vb_counts_from_volts(np.nan_to_num(vb, nan=cal.dead_time_vref * 0.08)),
        rpm=usable["rpm"],
        baro_kpa=usable["baro_kpa"],
        iat_c=usable["iat_c"],
        cal=cal,
    )
    measured = np.rint(usable["pulse_ms"].to_numpy(dtype=float) / PULSE_COUNT_MS)
    ts = usable["ecu_dead_time_counts"].to_numpy(dtype=float)
    usable["predicted_effective"] = pred.effective
    usable["measured_effective"] = measured - ts
    usable["vacuum_kpa"] = pred.vacuum_kpa
    usable["ratio"] = (measured - ts) / pred.effective
    result: pd.DataFrame = usable
    return result


def summarize_ratios(ratios: np.ndarray) -> dict[str, float]:
    if not len(ratios):
        return {"n": 0, "median": math.nan, "p10": math.nan, "p90": math.nan}
    return {
        "n": len(ratios),
        "median": float(np.median(ratios)),
        "p10": float(np.quantile(ratios, 0.1)),
        "p90": float(np.quantile(ratios, 0.9)),
    }
