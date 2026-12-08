"""Target AFR lookup: the load-axis refusal, the map, the per-revision choice (P02.13, P02.16)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
import pandas as pd

from src.refusal import ReasonedRefusal
from src.signals.afr.calibration import (
    DEFAULT_TARGET_LOAD_AXIS,
    DEFAULT_TARGET_LOAD_AXIS_UNIT,
    AfrCalibration,
    TargetAfrMap,
)
from src.signals.afr.flash_history import FlashHistory, NoFlashHistory, RecordedClockFlashHistory
from src.signals.fuel_cut import fuel_cut_rows
from src.signals.vehicle_signals import (
    LoadAxisChannel,
    load_axis_channels,
)

#: The target-map lookup's output and the per-bank errors built on it.
TARGET_AFR = "derived:TARGET_AFR"
AFR_ERROR_CHANNELS: tuple[str, ...] = ("derived:AFR_ERROR_B1", "derived:AFR_ERROR_B2")
#: Every channel whose value depends on the target map's load axis (P02.13).
TARGET_AFR_CHANNELS: tuple[str, ...] = (TARGET_AFR, *AFR_ERROR_CHANNELS)
#: Stable prefix of every load-axis refusal: in ``FeaturePolicy`` exclusions,
#: manifests and the lookup's own error.
LOAD_AXIS_UNVERIFIED = "load_axis_unverified"


class LoadAxisUnavailableError(ReasonedRefusal, ValueError):
    """The target map's load axis has no verified channel in its unit (P02.13).

    ``reason`` starts with :data:`LOAD_AXIS_UNVERIFIED`; it is the text the
    feature policy records for :data:`TARGET_AFR_CHANNELS`.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason, reason)

    @staticmethod
    def render(reason: str, detail: str) -> str:
        return reason


#: The unit a wide-frame column's values are in, per the catalogs that decoded
#: the frame, or ``None`` when no catalog gives one. The catalogs (the DID
#: catalog, the Mode 01 registry) sit above this layer, so the caller resolves
#: the unit and hands the resolver in:
#: ``src.preprocessing.channel_units.channel_units_for(<the decoding DID map>)``.
ChannelUnits = Callable[[str], str | None]

#: Catalog placeholders that are not a unit.
_NO_UNIT: frozenset[str] = frozenset({"", "unknown"})


def load_axis_refusal(
    axis: str = DEFAULT_TARGET_LOAD_AXIS,
    unit: str = DEFAULT_TARGET_LOAD_AXIS_UNIT,
    *,
    channel_units: ChannelUnits | None,
) -> str | None:
    """Why no channel may feed a table lookup on ``axis`` (in ``unit``), or
    ``None`` when a vehicle declares one whose *catalog* unit is ``unit``.

    The unit is never taken from the declaration. ``channel_units`` resolves it
    from the channel's own catalog entry. A declared channel the catalog gives
    no unit (absent, ``unknown``, or no catalog passed: ``None``) is refused, and
    so is one in another unit. This is the P02.13 defect (calculated load in %
    on a base-fuel-schedule axis in ms), and a declaration alone cannot relabel
    it.
    """
    declared = load_axis_channels(axis)
    if not declared:
        return (
            f"{LOAD_AXIS_UNVERIFIED}: no channel is verified to report the target map's "
            f"load axis {axis} ({unit}) on any vehicle "
            "(src.signals.vehicle_signals LOAD_AXIS_CHANNELS; P02.13, operator decision "
            "2026-09-27). Calculated load (obd:ENGINE_LOAD, %) is not this axis"
        )
    refused: list[str] = []
    for channel in declared:
        catalog_unit = None if channel_units is None else channel_units(channel.channel)
        if catalog_unit is None or catalog_unit.strip().lower() in _NO_UNIT:
            refused.append(f"{channel.channel} (the channel catalog gives it no unit)")
        elif catalog_unit != unit:
            refused.append(f"{channel.channel} (catalog unit {catalog_unit})")
    if refused:
        return (
            f"{LOAD_AXIS_UNVERIFIED}: the {axis} axis is in {unit}, and the declared "
            f"{', '.join(refused)} is not (P02.13)"
        )
    return None


def target_afr_refusal(
    target: TargetAfrMap | None, *, channel_units: ChannelUnits | None
) -> str | None:
    """Why ``derived:TARGET_AFR`` cannot be looked up on ``target``, or ``None``."""
    if target is None:
        return "no target AFR map is recorded for this tune revision"
    return load_axis_refusal(
        target.load_axis_name, target.load_axis_unit, channel_units=channel_units
    )


def target_load_axis(
    target: TargetAfrMap, frame: pd.DataFrame, *, channel_units: ChannelUnits | None
) -> LoadAxisChannel:
    """The verified channel that carries ``target``'s load axis in ``frame``.

    The only way the lookup gets its load input. Raises
    :class:`LoadAxisUnavailableError` when no vehicle declares a channel whose
    catalog unit is the axis unit (:func:`load_axis_refusal`), and ``KeyError``
    when the declared channel is not in ``frame``. There is no argument through
    which another column could be passed in.
    """
    refusal = target_afr_refusal(target, channel_units=channel_units)
    if refusal is not None:
        raise LoadAxisUnavailableError(refusal)
    for channel in load_axis_channels(target.load_axis_name):
        if channel.channel in frame:
            return channel
    raise KeyError(
        f"no verified {target.load_axis_name} channel is in the frame "
        f"({', '.join(c.channel for c in load_axis_channels(target.load_axis_name))})"
    )


def target_afr(
    frame: pd.DataFrame,
    target: TargetAfrMap,
    *,
    channel_units: ChannelUnits | None,
    rpm_column: str = "obd:RPM",
) -> pd.Series:
    """Bilinear lookup; rows outside the exported ROM grid stay unknown.

    The load input is the vehicle's verified channel for ``target``'s load axis
    (:func:`target_load_axis`), read from ``frame`` here. A caller cannot hand
    in a load series of its own, so the map is never looked up in a unit its
    axis is not in (P02.13).

    A point past an edge of either axis is read as that edge's row or column
    only where the map declares, with evidence, that the ECM does so
    (``load_axis_out_of_range`` / ``rpm_axis_out_of_range``, P02.15).
    Otherwise the row stays unknown.
    """
    axis = target_load_axis(target, frame, channel_units=channel_units)
    rpm = frame[rpm_column]
    rpm_values = pd.to_numeric(rpm, errors="coerce").to_numpy(dtype=float)
    load_values = pd.to_numeric(frame[axis.channel], errors="coerce").to_numpy(dtype=float)
    result = np.full(len(rpm_values), np.nan, dtype=float)
    grid = np.asarray(target.afr, dtype=float)
    rpm_axis = np.asarray(target.rpm_breakpoints, dtype=float)
    load_axis = np.asarray(target.load_breakpoints, dtype=float)
    inside = (
        np.isfinite(rpm_values)
        & np.isfinite(load_values)
        & ((rpm_values >= rpm_axis[0]) | target.clamps_below_first_rpm)
        & ((rpm_values <= rpm_axis[-1]) | target.clamps_above_last_rpm)
        & ((load_values >= load_axis[0]) | target.clamps_below_first_load)
        & ((load_values <= load_axis[-1]) | target.clamps_above_last_load)
    )
    if not inside.any():
        return pd.Series(result, index=rpm.index, dtype=float)
    # Bilinear in two vectorized passes: interpolate every rpm row along the
    # load axis at once, then blend the two bracketing rows per sample. A
    # per-row Python loop here costs ~20 s on a 40-minute drive.
    # Only a declared edge lets a point past it through ``inside``; clipping
    # makes the edge row or column explicit rather than leaning on the
    # interpolation's own end behaviour.
    selected_rpm = np.clip(rpm_values[inside], rpm_axis[0], rpm_axis[-1])
    selected_load = np.clip(load_values[inside], load_axis[0], load_axis[-1])
    along_load = np.column_stack([np.interp(selected_load, load_axis, row) for row in grid])
    upper = np.clip(np.searchsorted(rpm_axis, selected_rpm, side="left"), 1, len(rpm_axis) - 1)
    lower = upper - 1
    span = rpm_axis[upper] - rpm_axis[lower]
    fraction = np.where(span > 0, (selected_rpm - rpm_axis[lower]) / span, 0.0)
    rows = np.arange(len(selected_rpm))
    result[inside] = along_load[rows, lower] * (1.0 - fraction) + along_load[rows, upper] * fraction
    return pd.Series(result, index=rpm.index, dtype=float)


#: Stable prefixes of the reasons a row gets no target from its revision (P02.16).
TUNE_REVISION_UNKNOWN = "tune_revision_unknown"
TARGET_MAP_UNRECORDED = "target_map_unrecorded"


@dataclass(frozen=True)
class TargetRevisionRefusal:
    """Rows left without a target because of their tune revision."""

    #: The revision those rows ran on; ``None`` when none resolves.
    revision: str | None
    rows: int
    reason: str


@dataclass(frozen=True)
class TargetAfrLookup:
    """``derived:TARGET_AFR`` per row, each on its own revision's map."""

    values: pd.Series
    #: The revisions that produced a value on at least one row.
    revisions_used: tuple[str, ...]
    refusals: tuple[TargetRevisionRefusal, ...]
    #: Rows a map would have given a value but the ECM was in fuel cut
    #: (:func:`fuel_cut_rows`), so they have none.
    fuel_cut_rows: int = 0


def target_map_refusal(calibration: AfrCalibration, revision: str | None) -> str | None:
    """Why rows on ``revision`` get no target map, or ``None`` when one is recorded.

    Exact match only: a revision with no map of its own is refused, never
    given ``active_revision``'s or a neighbour's (P02.16).
    """
    if revision is None:
        return f"{TUNE_REVISION_UNKNOWN}: the flash history records no revision for these rows"
    if any(item.revision == revision for item in calibration.target_maps):
        return None
    recorded = ", ".join(item.revision for item in calibration.target_maps) or "none"
    return (
        f"{TARGET_MAP_UNRECORDED}: tune revision {revision} has no target AFR map in the "
        f"vehicle's afr_calibration.yaml (recorded: {recorded}). Its rows get no target "
        "rather than another revision's map (P02.16)"
    )


def target_afr_by_revision(
    frame: pd.DataFrame,
    calibration: AfrCalibration,
    flash_history: FlashHistory,
    *,
    channel_units: ChannelUnits | None,
    rpm_column: str = "obd:RPM",
    timestamp_column: str = "timestamp",
) -> TargetAfrLookup:
    """Look every row up on the map of the revision flashed when it was recorded.

    The revision is resolved per row, from the row's own timestamp, so a frame
    that concatenates sessions, or one session that spans a flash, gets each
    side's map. There is no argument through which a single revision could be
    applied to the whole frame. A row whose revision has no map, or that
    resolves to no revision, stays NaN and is named in
    :attr:`TargetAfrLookup.refusals`. A row in decel fuel cut
    (:func:`fuel_cut_rows`) has no target either, and is counted in
    :attr:`TargetAfrLookup.fuel_cut_rows`.

    Raises like :func:`target_afr` when the load axis is refused or its channel
    is not in ``frame``.
    """
    values = pd.Series(np.nan, index=frame.index, dtype=float)
    if timestamp_column not in frame:
        refusal = TargetRevisionRefusal(
            None,
            len(frame),
            f"{TUNE_REVISION_UNKNOWN}: the frame has no {timestamp_column!r} column, so no "
            "row's tune revision can be resolved",
        )
        return TargetAfrLookup(values, (), (refusal,) if len(frame) else ())
    resolved = flash_history.revisions_at(frame[timestamp_column])
    labels = pd.Series(resolved.to_numpy(dtype=object), index=frame.index, dtype=object)
    known = labels.notna()
    used: list[str] = []
    refusals: list[TargetRevisionRefusal] = []
    if not known.all():
        # A replay wraps the history in RecordedClockFlashHistory; the cause of
        # an unreadable registry is on the history it wraps.
        underlying = (
            flash_history.base
            if isinstance(flash_history, RecordedClockFlashHistory)
            else flash_history
        )
        reason = (
            f"{TUNE_REVISION_UNKNOWN}: {underlying.reason}"
            if isinstance(underlying, NoFlashHistory)
            else target_map_refusal(calibration, None)
        )
        refusals.append(TargetRevisionRefusal(None, int((~known).sum()), str(reason)))
    maps = {item.revision: item for item in calibration.target_maps}
    for revision in dict.fromkeys(str(label) for label in labels[known]):
        rows = labels == revision
        why = target_map_refusal(calibration, revision)
        if why is not None:
            refusals.append(TargetRevisionRefusal(revision, int(rows.sum()), why))
            continue
        values.loc[rows] = target_afr(
            frame.loc[rows], maps[revision], channel_units=channel_units, rpm_column=rpm_column
        )
        used.append(revision)
    cut = fuel_cut_rows(frame) & values.notna()
    values = values.where(~cut)
    return TargetAfrLookup(values, tuple(used), tuple(refusals), int(cut.sum()))
