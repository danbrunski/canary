"""Which timing and fuel target would make more torque: a Monte Carlo sweep
over the operating points a truck actually drove.

Replaces ``paired_scenarios.optimise``, which only ever refused (operator,
2026-12-27: "remove refusals, those are blocking progress"). For each rpm x
load cell it takes the timing and fuel target the running tune logged there,
tries every stated step away from them, and scores each by indicated torque at
the same air::

    gain = eta(lambda') eta(spark') / (eta(lambda) eta(spark)) - 1

``eta`` are the torque plant's own shapes (:func:`torque_plant.lambda_efficiency`,
:func:`torque_plant.spark_efficiency`). Air, friction, pumping and the blower's
drive power are the same on both sides of the ratio.

What is measured and what is drawn:

* **Measured, from the drives:** timing, asked phi, knock retard, and how much
  of the asked fuel arrives (``delivery = lambda x phi``, lambda read
  ``lambda_delay_s`` after the request). Delivery is resampled drive first,
  then a read within it: it moves between drives, so pooling the reads would
  understate it.
* **Drawn, because nothing on the truck has measured it:** MBT, the spark
  curve, and the three lambda-curve numbers, each uniform over the registry's
  bracket (``torque_plant_tq0.yaml``). The registry was declared for the engine
  before the supercharger; the shapes are dimensionless and generic, the
  brackets are not this engine's.

So the answer is a spread, and where the spread straddles zero the sweep says
which unknown is responsible (:attr:`CellSweep.drivers`): that is the thing to
measure. **Knock is not modelled.** More timing scores better right up to MBT
because nothing here knows where the engine knocks; every setting therefore
carries whether the truck has run that much timing, and that lean, in that cell
(``timing_driven``, ``lambda_driven``).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from numpy.random import PCG64, Generator
from numpy.typing import NDArray

from src.analysis.channels import read_channels
from src.analysis.sim_contract import SimulationRefusalError
from src.analysis.torque_plant import TorquePlantProfile, lambda_efficiency, spark_efficiency
from src.signals.series import nearest_value, pair_series, series_of
from src.signals.time_lookup import previous_sample_indices

TOOL_VERSION = "1"

FloatArray = NDArray[np.float64]

#: The anchor: the ECM's load word, one row per read.
LOAD_SPEC = "did:ECM_AIR_CHARGE"
#: Column -> channel, paired with the anchor on the acquisition clock.
PAIRED_SPECS: dict[str, str] = {
    "rpm": "mem:ECM_ENGINE_SPEED_RAM",
    "spark": "mem:ECM_IGNITION_TIMING_RAM",
    "phi": "mem:ECM_TARGET_EQUIV_RATIO",
    "knock_deg": "mem:ECM_KNOCK_RETARD",
}
LAMBDA_SPEC = "obd:O2_WR_LAMBDA_S1"
#: Read whenever the target word says "no fuel" instead of a mixture: a lift or
#: a shift, which ends a stretch. Optional: a drive with none never cut fuel.
CUT_SPEC = "mem:ECM_TARGET_EQUIV_RATIO_SENTINEL"
#: Optional context: the air temperature the knock record was made in.
INTAKE_SPEC = "obd:INTAKE_TEMP"
#: The farthest a paired read may sit from its anchor. One session window reads
#: them all, so this bounds a dropped read, not the normal gap.
PAIR_TOLERANCE_S = 0.4
INTAKE_TOLERANCE_S = 5.0
#: A stretch with no phi read for this long is not known to be unbroken.
STRETCH_GAP_S = 1.5
#: Asked phi above this is enrichment: open loop, so delivery is what arrived.
ENRICHED_PHI = 1.05

#: The unmeasured numbers, in the order they are drawn.
DRAWN: tuple[str, ...] = (
    "spark_mbt_advance",
    "spark_efficiency_curvature",
    "lambda_peak",
    "lambda_peak_gain",
    "lambda_rich_curvature",
)
CAVEATS: tuple[str, ...] = (
    "knock_not_modelled: more timing scores better up to MBT whatever the engine would do; "
    "timing_driven says whether the truck has run that much there",
    "held_airflow: indicated torque at the same air, so a change that moves airflow or blower "
    "drive power is not in it",
    "parameters_not_measured: MBT and the spark and lambda curves are declared ranges, not this "
    "engine's numbers; a step that wins in every draw may win only because its range starts there "
    "(mbt_range_deg, and the plant's lambda_peak bracket)",
    "heat_not_modelled: a leaner mixture's exhaust and charge temperature are not in it",
)


# -- the drives --------------------------------------------------------------------------


def _stretches(t: FloatArray, phi: FloatArray, cut_t: FloatArray) -> tuple[FloatArray, FloatArray]:
    """First and last read time of every unbroken enriched stretch: phi reads
    above :data:`ENRICHED_PHI` with no fuel-cut read among them and no gap over
    :data:`STRETCH_GAP_S`."""
    times = np.concatenate([t, cut_t])
    order = np.argsort(times, kind="stable")
    times = times[order]
    rich = np.concatenate([phi > ENRICHED_PHI, np.zeros(len(cut_t), dtype=bool)])[order]
    joins = np.r_[False, rich[1:] & rich[:-1] & (np.diff(times) <= STRETCH_GAP_S)]
    starts = np.flatnonzero(rich & ~joins)
    ends = np.flatnonzero(rich & ~np.r_[joins[1:], False])
    return times[starts], times[ends]


def read_points(
    session: Path, *, load_point_scaler: int, lambda_delay_s: float, settle_s: float
) -> pd.DataFrame:
    """One row per settled, enriched load read of a drive: ``rpm``, ``load``
    (the timing and fuel tables' X), ``spark``, ``phi``, ``knock_deg``,
    ``lam`` (read ``lambda_delay_s`` later) and ``delivery``.

    Settled is ``settle_s`` or more into an unbroken enriched stretch, with the
    stretch still running when lambda is read: the sensor lags, so an earlier
    read describes the mixture before the pull and a later one the lift."""
    specs = [LOAD_SPEC, *PAIRED_SPECS.values(), LAMBDA_SPEC]
    long = read_channels(session, [*specs, CUT_SPEC, INTAKE_SPEC], acquired_time=True)
    absent = sorted(set(specs) - set(long["spec"].unique()))
    if absent:
        raise SimulationRefusalError(
            "channels_not_captured",
            f"{session.name} never recorded {absent}: record the drive on the tuning profile",
        )
    loads = series_of(long, LOAD_SPEC)
    t = loads.times
    frame = pd.DataFrame({"t": t, "load": loads.values * 128.0 / load_point_scaler})
    for column, spec in PAIRED_SPECS.items():
        frame[column] = pair_series(t, series_of(long, spec), PAIR_TOLERANCE_S)
    lam = series_of(long, LAMBDA_SPEC)
    frame["lam"] = pair_series(t + lambda_delay_s, lam, PAIR_TOLERANCE_S)
    # A slow channel: the nearest read, reused, not a one-to-one pair.
    frame["intake_c"] = nearest_value(series_of(long, INTAKE_SPEC), t, INTAKE_TOLERANCE_S)
    asked = series_of(long, PAIRED_SPECS["phi"])
    began, ended = _stretches(asked.times, asked.values, series_of(long, CUT_SPEC).times)
    if len(began):
        k = previous_sample_indices(began, t, max_age_s=math.inf)
        at = np.maximum(k, 0)
        kept = frame[
            (k >= 0) & (t - began[at] >= settle_s) & (t + lambda_delay_s <= ended[at])
        ].copy()
    else:
        kept = frame.iloc[:0].copy()
    kept["delivery"] = kept["lam"] * kept["phi"]
    kept["session"] = session.name
    complete: pd.DataFrame = kept.dropna(subset=["rpm", "spark", "phi", "lam"])
    return complete.reset_index(drop=True)


# -- the sweep ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SweepSettings:
    """What is tried and how it is sampled. Every field is the caller's."""

    #: Degrees added to the running tune's timing.
    timing_steps_deg: tuple[float, ...]
    #: Percent added to the running tune's asked phi (negative is leaner).
    phi_steps_pct: tuple[float, ...]
    draws: int
    seed: int
    #: A cell with fewer settled reads than this is listed, not swept.
    min_reads: int

    def __post_init__(self) -> None:
        if self.draws < 1 or self.min_reads < 1 or self.seed < 0:
            raise SimulationRefusalError(
                "settings_invalid", "draws and min_reads must be 1 or more, seed 0 or more"
            )
        if not self.timing_steps_deg or not self.phi_steps_pct:
            raise SimulationRefusalError("settings_invalid", "state at least one step of each")
        if min(self.phi_steps_pct) <= -100.0:
            raise SimulationRefusalError("settings_invalid", "a phi step must leave some fuel")


@dataclass(frozen=True)
class SettingScore:
    """One timing and fuel step in one cell. Gains are percent torque."""

    timing_step_deg: float
    phi_step_pct: float
    spark_deg: float
    phi: float
    gain_p05: float
    gain_p50: float
    gain_p95: float
    #: Share of draws in which this beats the running setting.
    better_share: float
    lambda_p05: float
    lambda_p50: float
    lambda_p95: float
    #: The truck ran at least this much timing in this cell with no retard.
    timing_driven: bool
    #: The truck ran at least this lean in this cell, settled.
    lambda_driven: bool


@dataclass(frozen=True)
class CellSweep:
    rpm: tuple[float, float]
    load: tuple[float, float]
    reads: int
    drives: int
    #: The running tune's medians here.
    spark_deg: float
    phi: float
    lam: float
    #: Most negative knock retard logged here, and the warmest intake air.
    worst_knock_deg: float | None
    warmest_intake_c: float | None
    #: MBT values drawn: the registry's bracket, kept within the spark curve's
    #: declared distance of every timing tried.
    mbt_range_deg: tuple[float, float]
    settings: tuple[SettingScore, ...]
    #: Highest median gain, and highest gain on the pessimistic 5 % side.
    best_by_median: int
    best_by_p05: int
    #: Rank correlation of the best-by-median setting's gain with each drawn
    #: number, largest first: what to measure to narrow this cell.
    drivers: Mapping[str, float]


@dataclass(frozen=True)
class SweepResult:
    label: str
    cells: tuple[CellSweep, ...]
    #: Cells with too few reads: ``(rpm band, load band, reads)``.
    thin: tuple[tuple[tuple[float, float], tuple[float, float], int], ...]
    caveats: tuple[str, ...]
    provenance: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _bands(edges: Sequence[float], name: str) -> list[tuple[float, float]]:
    e = [float(v) for v in edges]
    if len(e) < 2 or any(b <= a for a, b in zip(e, e[1:], strict=False)):
        raise SimulationRefusalError("edges_invalid", f"{name} edges must rise: {e}")
    return list(zip(e, e[1:], strict=False))


def _ranks(x: FloatArray) -> FloatArray:
    return np.asarray(pd.Series(x).rank(), dtype=np.float64)


def _drivers(gain: FloatArray, drawn: Mapping[str, FloatArray]) -> dict[str, float]:
    if np.ptp(gain) == 0.0:
        return {}
    g = _ranks(gain)
    out = {k: float(np.corrcoef(g, _ranks(v))[0, 1]) for k, v in drawn.items() if np.ptp(v) > 0}
    return dict(sorted(out.items(), key=lambda kv: -abs(kv[1])))


def _draw_delivery(reads: pd.DataFrame, draws: int, rng: Generator) -> FloatArray:
    """A drive, then a read within it, per draw."""
    groups = [g["delivery"].to_numpy(dtype=float) for _, g in reads.groupby("session")]
    which = rng.integers(0, len(groups), size=draws)
    u = rng.random(draws)
    return np.array([groups[w][int(x * len(groups[w]))] for w, x in zip(which, u, strict=True)])


def sweep(
    base: pd.DataFrame,
    delivery: pd.DataFrame,
    plant: TorquePlantProfile,
    settings: SweepSettings,
    *,
    rpm_edges: Sequence[float],
    load_edges: Sequence[float],
    provenance: Mapping[str, Any] | None = None,
) -> SweepResult:
    """Score every step in every cell. ``base`` is :func:`read_points` of the
    running tune's drives (its timing, phi and knock record are the starting
    point); ``delivery`` the drives fuel delivery is drawn from, which may add
    other tunes on the same engine."""
    brackets: dict[str, tuple[float, float]] = {}
    for name in DRAWN:
        b = plant.registry.get(name).bracket
        if b is None:
            raise SimulationRefusalError("bracket_missing", f"{name} has no declared range")
        brackets[name] = b
    reach = plant.structure.spark_shape_valid_within_deg
    cells: list[CellSweep] = []
    thin: list[tuple[tuple[float, float], tuple[float, float], int]] = []
    for r, rpm in enumerate(_bands(rpm_edges, "rpm")):
        for c, load in enumerate(_bands(load_edges, "load")):

            def here(
                f: pd.DataFrame,
                rpm: tuple[float, float] = rpm,
                load: tuple[float, float] = load,
            ) -> pd.DataFrame:
                inside = f["rpm"].between(*rpm, inclusive="left")
                kept: pd.DataFrame = f[inside & f["load"].between(*load, inclusive="left")]
                return kept

            mine, delivered = here(base), here(delivery)
            if len(mine) < settings.min_reads or not len(delivered):
                if len(mine):
                    thin.append((rpm, load, len(mine)))
                continue
            # Its own stream per cell, so adding a cell never moves another's.
            rng = Generator(PCG64([settings.seed, r, c]))
            cells.append(_cell(mine, delivered, brackets, reach, settings, rng, rpm=rpm, load=load))
    return SweepResult(
        label="simulation",
        cells=tuple(cells),
        thin=tuple(thin),
        caveats=CAVEATS,
        provenance={
            "tool": "tune_sweep",
            "tool_version": TOOL_VERSION,
            "plant_version": plant.plant_version,
            "plant_hardware": plant.hardware_configuration,
            "settings": asdict(settings),
            **(provenance or {}),
        },
    )


def _cell(
    mine: pd.DataFrame,
    delivered: pd.DataFrame,
    brackets: Mapping[str, tuple[float, float]],
    reach: float,
    settings: SweepSettings,
    rng: Generator,
    *,
    rpm: tuple[float, float],
    load: tuple[float, float],
) -> CellSweep:
    spark, phi = float(mine["spark"].median()), float(mine["phi"].median())
    tried = [spark, *(spark + s for s in settings.timing_steps_deg)]
    lo, hi = brackets["spark_mbt_advance"]
    mbt_range = (max(lo, max(tried) - reach), min(hi, min(tried) + reach))
    if mbt_range[0] >= mbt_range[1]:
        raise SimulationRefusalError(
            "timing_steps_too_wide",
            f"timing {min(tried):.1f} to {max(tried):.1f} deg spans more than the spark curve "
            f"holds over (within {reach:g} deg of MBT)",
        )
    n = settings.draws
    ranges = {**brackets, "spark_mbt_advance": mbt_range}
    drawn = {name: rng.uniform(*ranges[name], size=n) for name in DRAWN}
    arrives = _draw_delivery(delivered, n, rng)

    def eta(spark_deg: float, asked: float) -> tuple[FloatArray, FloatArray]:
        lam = arrives / asked
        mixture = lambda_efficiency(
            lam, drawn["lambda_peak"], drawn["lambda_peak_gain"], drawn["lambda_rich_curvature"]
        )
        timing = spark_efficiency(
            drawn["spark_mbt_advance"] - spark_deg, drawn["spark_efficiency_curvature"]
        )
        return mixture * timing, lam

    now, _ = eta(spark, phi)
    ran = mine[mine["knock_deg"].fillna(0.0) >= 0.0]
    most_spark = float(ran["spark"].max()) if len(ran) else -math.inf
    leanest = float(mine["lam"].max())
    scores: list[SettingScore] = []
    gains: list[FloatArray] = []
    for step in settings.timing_steps_deg:
        for pct in settings.phi_steps_pct:
            asked = phi * (1.0 + pct / 100.0)
            value, lam = eta(spark + step, asked)
            gain = 100.0 * (value / now - 1.0)
            q = np.quantile(gain, [0.05, 0.5, 0.95])
            lq = np.quantile(lam, [0.05, 0.5, 0.95])
            gains.append(gain)
            scores.append(
                SettingScore(
                    timing_step_deg=step,
                    phi_step_pct=pct,
                    spark_deg=spark + step,
                    phi=asked,
                    gain_p05=float(q[0]),
                    gain_p50=float(q[1]),
                    gain_p95=float(q[2]),
                    better_share=float(np.mean(gain > 0.0)),
                    lambda_p05=float(lq[0]),
                    lambda_p50=float(lq[1]),
                    lambda_p95=float(lq[2]),
                    timing_driven=spark + step <= most_spark,
                    lambda_driven=float(lq[1]) <= leanest,
                )
            )
    by_median = max(range(len(scores)), key=lambda i: scores[i].gain_p50)
    knock = mine["knock_deg"].dropna()
    intake = mine["intake_c"].dropna()
    return CellSweep(
        rpm=rpm,
        load=load,
        reads=len(mine),
        drives=int(delivered["session"].nunique()),
        spark_deg=spark,
        phi=phi,
        lam=float(mine["lam"].median()),
        worst_knock_deg=float(knock.min()) if len(knock) else None,
        warmest_intake_c=float(intake.max()) if len(intake) else None,
        mbt_range_deg=mbt_range,
        settings=tuple(scores),
        best_by_median=by_median,
        best_by_p05=max(range(len(scores)), key=lambda i: scores[i].gain_p05),
        drivers=_drivers(gains[by_median], {**drawn, "delivery": arrives}),
    )


__all__ = [
    "CAVEATS",
    "DRAWN",
    "CellSweep",
    "SettingScore",
    "SweepResult",
    "SweepSettings",
    "read_points",
    "sweep",
]
