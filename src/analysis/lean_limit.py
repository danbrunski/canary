"""How much fuel a set of RAM table changes takes away at high load (W12.F3a).

Each table has a limit of its own, and small lean steps in several of them add up. Closed
loop does not correct them at full pedal. :func:`leanest` works out the fuel the tables give
after the change over what they gave before it, for the **same real air and rpm**, and
returns the worst point.

It follows the ECM's own chain (:mod:`src.decode.air_charge`,
:mod:`src.analysis.injector_pulse`)::

    airflow = curve[sensor reading]
    schedule = K x airflow / rpm x Fuel Comp[rpm, throttle fill]   (held under a ceiling)
    load X   = schedule x 128 / load scale
    fuel     = schedule x target[rpm, X] x injector-flow scaler

With the full-pedal switch on, the target is the last column whatever the load.

**The target is read at the load the flashed tables give, before and after.** Less schedule
also moves that lookup to a lighter load, where a tune asks for less fuel. That is real, but it
slides along the flashed targets and asks nothing the tune does not already ask at a little less
air, and at full pedal it does not happen. Counting it made the limit mean something else: on
the 2026-12-29 tune, whose targets step by 5 % between loads 127 and 128, K at -0.35 % read as
2.2 % lean.

**A fuel target says how lean it is; the other tables do not.** So lowering one counts only
where the target it leaves is under ``leanest_target``: down to there the operator asked for
that mixture, however rich the flashed cell was. Everything the other tables take still counts.

**Receiver version 3's pressure correction counts by the most it could take away with a wrong
reading** (:meth:`src.analysis.flow_correction.FlowCorrection.most_lean_percent`), as if it did
so everywhere. With a good reading the engine gets the mixture the tune asks for.

The arithmetic is the same without the ECM's rounding to whole counts. Left out: the pressure
correction the ECM bases on its own estimate of the load, about 0.1 %
for a 3 % change of schedule. Pure: no file, no transport.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import ArrayLike, NDArray
from pydantic import Field, model_validator

from src.analysis.air_charge_twin import (
    ECM_RPM_PER_COUNT,
    FLOW_MULTIPLIER_OFFSET,
    SPEED_MULTIPLIER_OFFSET,
)
from src.analysis.rom_map import DTYPE_BYTES, RomMap, Table
from src.decode.air_charge import SPEED_WORD_RATIO, TP_SCALE
from src.refusal import ReasonedRefusal
from src.strict_model import FrozenStrictModel

TARGETS = "fuel_targets"
COMPENSATION = "fuel_compensation"
K = "k_constant"
FLOW = "injector_flow_scaler"
AIRFLOW = "maf_transfer_curve"
#: The tables the fuel is made from. No other live table changes it at a given air.
FUEL_TABLES = (TARGETS, COMPENSATION, K, FLOW, AIRFLOW)

_LOAD_SCALE = "load_point_scaler"
_CEILING = "bfs_ceiling"
#: Load X at a schedule equal to the load scale (``0x03CC04``).
_LOAD_UNITY = 128
#: 1.0 in a Fuel Comp cell.
_COMPENSATION_UNITY = 128
#: The ceiling curve's 16 points are 16 counts of 25 rpm apart (``0x026BBC``).
_CEILING_RPM_STEP = 400.0

Floats = NDArray[np.float64]


class LeanLimitError(ReasonedRefusal, ValueError):
    """The flash bytes the check depends on make no sense, so nothing can be worked out."""


class FullPedal(FrozenStrictModel):
    """Where the full-pedal switch can be on: it reads the last target column."""

    load_from: int = Field(ge=0, le=0xFF)
    fuel_comp_load_from: int = Field(ge=0, le=0xFF)


class LeanLimit(FrozenStrictModel):
    """``combined_lean`` in ``ram_tables.yaml``. Loads are raw ECM counts."""

    #: All tables together, against the flashed ones.
    max_percent: float = Field(gt=0, lt=100)
    #: High load is where the flashed target is at least this (raw; 128 is stoichiometric).
    target_from: int = Field(gt=128, le=0xFF)
    #: A target lowered to this or above is not counted (raw; fewer counts is leaner).
    leanest_target: int = Field(gt=128, le=0xFF)
    #: The least throttle fill, Fuel Comp's load axis, that high load comes with.
    fuel_comp_load_from: int = Field(ge=0, le=0xFF)
    full_pedal: FullPedal
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _full_pedal_is_high_load(self) -> LeanLimit:
        if self.full_pedal.fuel_comp_load_from < self.fuel_comp_load_from:
            raise ValueError("combined_lean: full pedal starts below the least fill of high load")
        if self.leanest_target < self.target_from:
            raise ValueError("combined_lean: leanest_target is leaner than where high load starts")
        return self


@dataclass(frozen=True)
class FlashSource:
    """Bytes the fuel depends on that no RAM table holds."""

    name: str
    address: int
    size: int


def fuel_sources(rom_map: RomMap, live: Collection[str]) -> tuple[FlashSource, ...]:
    """What to read from flash beside the live tables: the axes, the scales, and any of
    :data:`FUEL_TABLES` this program has no RAM copy of."""
    try:
        looked_up = [rom_map.table(TARGETS).axes, rom_map.table(COMPENSATION).axes]
        axes = [name for both in looked_up for name in (both.rows, both.cols)]
        named = [
            *(rom_map.table(name or "axis") for name in axes),
            rom_map.table(_LOAD_SCALE),
            rom_map.table(_CEILING),
            *(rom_map.table(name) for name in FUEL_TABLES if name not in live),
        ]
    except KeyError as exc:
        raise ValueError(f"the ROM map has no {exc}, which the lean limit needs") from exc
    sources = []
    for table in named:
        if table.offset is None:
            raise ValueError(f"{table.id} has no flash address of its own in the ROM map")
        sources.append(FlashSource(table.id, table.offset, table.size))
    sources += [
        FlashSource("flow_multiplier", FLOW_MULTIPLIER_OFFSET, 1),
        FlashSource("speed_multiplier", SPEED_MULTIPLIER_OFFSET, 1),
    ]
    return tuple(sources)


def read_sources(
    sources: tuple[FlashSource, ...], read: Callable[[int, int], bytes]
) -> dict[str, bytes]:
    return {source.name: read(source.address, source.size) for source in sources}


@dataclass(frozen=True)
class Leanest:
    """The operating point a change leans most."""

    #: Less fuel than the flashed tables deliver there, a target lowered no further than
    #: ``leanest_target`` left out; negative when every point is richer.
    percent: float
    rpm: float
    #: The ECM's load count X with the flashed tables, and the schedule it stands for.
    load: float
    schedule: float
    full_pedal: bool
    #: What each table does to the fuel there, %: negative is leaner. Their product is
    #: ``percent``, so a lowered target that is not counted is 0.
    parts: Mapping[str, float]


def cells(raw: bytes, table: Table) -> Floats:
    kind = ">u2" if DTYPE_BYTES[table.dtype] == 2 else ">u1"
    return np.frombuffer(raw, dtype=kind).astype(float).reshape(table.rows, table.cols)


@dataclass(frozen=True)
class _Weights:
    low: NDArray[np.intp]
    high: NDArray[np.intp]
    part: Floats

    def of(self, values: Floats) -> Floats:
        """``values`` (last axis the breakpoints) between its two nearest breakpoints."""
        below: Floats = values[..., self.low]
        return below + (values[..., self.high] - below) * self.part


def _along(edges: Floats, at: ArrayLike) -> _Weights:
    """The ECM's axis search: held at either end."""
    where = np.asarray(at, dtype=float)
    low = np.clip(np.searchsorted(edges, where, side="right") - 1, 0, len(edges) - 1)
    high = np.minimum(low + 1, len(edges) - 1)
    span = np.where(high > low, edges[high] - edges[low], 1.0)
    return _Weights(low, high, np.clip((where - edges[low]) / span, 0.0, 1.0) * (high > low))


def _between(points: Floats, steps: int) -> Floats:
    """``points`` with ``steps - 1`` more between each two."""
    index = np.arange(len(points), dtype=float)
    fine: Floats = np.interp(np.arange((len(points) - 1) * steps + 1) / steps, index, points)
    return fine


@dataclass(frozen=True)
class _Flash:
    """:func:`read_sources`' bytes as numbers."""

    target_rpm: Floats
    target_load: Floats
    compensation_rpm: Floats
    compensation_load: Floats
    load_scale: float
    ceiling: Floats
    #: Schedule = K x airflow x Fuel Comp x this / rpm.
    gain: float
    fixed: Mapping[str, Floats]

    @classmethod
    def of(cls, held: Mapping[str, bytes], rom_map: RomMap) -> _Flash:
        def table(name: str) -> Floats:
            return cells(held[name], rom_map.table(name))

        def axis(name: str | None) -> Floats:
            assert name is not None  # fuel_sources
            points, decode = table(name).ravel(), rom_map.table(name).decode
            if np.any(np.diff(points) <= 0):
                raise LeanLimitError(
                    "axis_not_rising", f"{name} in the ECM's flash is {points.astype(int).tolist()}"
                )
            if decode is None or decode.unit != "rpm":
                return points
            assert decode.scale is not None
            return points * decode.scale + decode.offset

        targets, compensation = rom_map.table(TARGETS), rom_map.table(COMPENSATION)
        scale = float(table(_LOAD_SCALE)[0, 0])
        flow, slowest = held["flow_multiplier"][0], held["speed_multiplier"][0]
        if not (scale and flow and slowest):
            raise LeanLimitError(
                "zero_scale", "the ECM's load scale, flow multiplier or speed multiplier is 0"
            )
        speed_per_rpm = SPEED_WORD_RATIO / ECM_RPM_PER_COUNT
        return cls(
            target_rpm=axis(targets.axes.rows),
            target_load=axis(targets.axes.cols),
            compensation_rpm=axis(compensation.axes.rows),
            compensation_load=axis(compensation.axes.cols),
            load_scale=scale,
            ceiling=table(_CEILING).ravel() * 256,
            gain=flow / 256 / (slowest * speed_per_rpm) * TP_SCALE / 65536 * 4,
            fixed={name: table(name) for name in FUEL_TABLES if name in held},
        )


def leanest(
    limit: LeanLimit,
    rom_map: RomMap,
    held: Mapping[str, bytes],
    before: Mapping[str, bytes],
    after: Mapping[str, bytes],
    everywhere: Mapping[str, float] | None = None,
) -> Leanest | None:
    """The high-load point that ``after`` leans most against ``before``, counted as the
    module says.

    ``held`` is what :func:`read_sources` returned. ``before`` and ``after`` are the bytes
    of the live tables; the ones not in :data:`FUEL_TABLES` are ignored. ``everywhere`` is
    what other live tables multiply the fuel by at any load, by name. ``None`` when no
    fuel table differs and it is empty.
    """
    everywhere = everywhere or {}
    live = [name for name in FUEL_TABLES if name in before]
    if not everywhere and all(before[name] == after[name] for name in live):
        return None
    flash = _Flash.of(held, rom_map)
    old, new = (
        {**flash.fixed, **{name: cells(side[name], rom_map.table(name)) for name in live}}
        for side in (before, after)
    )

    # Every breakpoint of either rpm axis, so a cell is met at its full weight.
    rpm = np.union1d(flash.target_rpm, flash.compensation_rpm)
    rpm = _between(rpm[rpm >= flash.target_rpm[0]], 2)[:, None, None]
    pedal = limit.full_pedal
    fill = np.union1d(
        flash.compensation_load, [limit.fuel_comp_load_from, pedal.fuel_comp_load_from]
    )
    fill = fill[fill >= limit.fuel_comp_load_from]

    def compensation(tables: Mapping[str, Floats]) -> Floats:
        by_load = _along(flash.compensation_load, fill).of(tables[COMPENSATION])
        by_rpm = _along(flash.compensation_rpm, rpm[:, 0, 0]).of(by_load.T).T
        found: Floats = by_rpm[:, :, None] / _COMPENSATION_UNITY
        return found

    comp_old, comp_new = compensation(old), compensation(new)
    k_old, k_new = float(old[K][0, 0]), float(new[K][0, 0])
    flow_old, flow_new = float(old[FLOW][0, 0]), float(new[FLOW][0, 0])
    if not (k_old and flow_old and comp_old.all()):
        raise LeanLimitError("zero_fuel", "the flashed K, injector scaler or Fuel Comp is 0")
    curve_old, curve_new = old[AIRFLOW].ravel(), new[AIRFLOW].ravel()
    index = np.arange(len(curve_old), dtype=float)
    per_air = flash.gain / rpm

    # The same air is the same sensor reading: every cell of the curve and four steps
    # between, and wherever the load crosses a column of the targets.
    columns = np.append(_between(flash.target_load, 4), pedal.load_from)
    wanted = columns * flash.load_scale / _LOAD_UNITY / (per_air * k_old * comp_old)
    at_columns = np.interp(wanted, np.maximum.accumulate(curve_old), index)
    steps = _between(index, 4)
    reading = np.concatenate(
        [np.broadcast_to(steps, (*at_columns.shape[:2], len(steps))), at_columns], axis=2
    )
    air_old, air_new = (np.interp(reading, index, curve) for curve in (curve_old, curve_new))

    ceiling = np.interp(rpm / _CEILING_RPM_STEP, np.arange(len(flash.ceiling)), flash.ceiling)
    schedule_old = np.minimum(per_air * k_old * comp_old * air_old, ceiling)
    schedule_new = np.minimum(per_air * k_new * comp_new * air_new, ceiling)
    load = np.minimum(schedule_old * _LOAD_UNITY / flash.load_scale, 0xFF)

    row = _along(flash.target_rpm, rpm[:, 0, 0])
    rows_old, rows_new = (row.of(tables[TARGETS].T).T for tables in (old, new))
    which, at = np.arange(len(rpm))[:, None, None], _along(flash.target_load, load)

    def target(rows: Floats) -> Floats:
        below: Floats = rows[which, at.low]
        return below + (rows[which, at.high] - below) * at.part

    target_old, target_new = target(rows_old), target(rows_new)
    full_old, full_new = (rows[:, -1][:, None, None] for rows in (rows_old, rows_new))

    with np.errstate(divide="ignore", invalid="ignore"):
        delivered = np.where(schedule_old > 0, schedule_new / schedule_old, 1.0)
    delivered = delivered * flow_new / flow_old * math.prod(everywhere.values())

    def asked(new: Floats, old: Floats) -> Floats:
        """What the target does to the fuel, as far as it counts."""
        with np.errstate(divide="ignore", invalid="ignore"):
            change = new / old
        counted: Floats = np.where(new >= limit.leanest_target, np.maximum(change, 1.0), change)
        return counted

    target_change, full_change = asked(target_new, target_old), asked(full_new, full_old)
    by_load = np.where(
        (target_old >= limit.target_from) & (load >= flash.target_load[0]),
        delivered * target_change,
        np.inf,
    )
    at_full = np.where(
        (load >= pedal.load_from) & (fill[None, :, None] >= pedal.fuel_comp_load_from),
        delivered * full_change,
        np.inf,
    )
    full_pedal = bool(at_full.min() <= by_load.min())
    ratios = at_full if full_pedal else by_load
    if not np.isfinite(ratios.min()):
        raise LeanLimitError("no_high_load", "no load the ECM can see counts as high load")
    worst = np.unravel_index(int(np.argmin(ratios)), ratios.shape)
    r, f, _ = worst

    def change(now: Any, was: Any) -> float:
        return (float(now) / float(was) - 1) * 100

    parts = {
        FLOW: change(flow_new, flow_old),
        K: change(k_new, k_old),
        AIRFLOW: change(air_new[worst], air_old[worst]) if air_old[worst] else 0.0,
        COMPENSATION: change(comp_new[r, f, 0], comp_old[r, f, 0]),
        **{name: change(factor, 1.0) for name, factor in everywhere.items()},
        TARGETS: change(full_change[r, 0, 0] if full_pedal else target_change[worst], 1.0),
    }
    return Leanest(
        percent=(1 - float(ratios[worst])) * 100,
        rpm=float(rpm[r, 0, 0]),
        load=float(load[worst]),
        schedule=float(schedule_old[worst]),
        full_pedal=full_pedal,
        parts=parts,
    )


__all__ = [
    "FUEL_TABLES",
    "FlashSource",
    "FullPedal",
    "LeanLimit",
    "LeanLimitError",
    "Leanest",
    "fuel_sources",
    "leanest",
    "read_sources",
]
