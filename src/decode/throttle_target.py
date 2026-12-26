"""From a torque limit to the throttle opening the ECM targets, integer for integer (E09.5).

The electronic throttle asks for an opening in three steps
(``docs/ecu-firmware-analysis.md``, "The enrichment switch tests target throttle"):

1. ``0x075A16`` reads the engine torque map backwards: the row at the current engine
   speed, then the air quantity at which that row gives the demanded torque.
2. ``0x0756E0`` turns the air quantity into a throttle area per swept volume (one of two
   curves, split at ``0xFC00``) and multiplies by engine speed and cal ``0x8D25``. From
   ``0xFD50`` it stops limiting: the area then follows the pedal's own request.
3. ``0x07248C`` turns the area into a position, through the pair the air model uses the
   other way round.

A torque limit (``0x073474``) caps the demand in step 1, so the same steps give the
highest opening a limit allows. That is a *target*: the ECM adds the idle-air area
afterwards (``0x0752C0``), so the plate sits slightly above it.

Tables are arguments the caller reads from the image; nothing here reads a file.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from src.decode.ecm_lookup import (
    WORD_MAX,
    interpolate_q16,
    lookup_curve_q16,
    require_word,
    search_axis,
)

#: The torque map's cells and the demand it is searched with are biased by this.
TORQUE_BIAS = 0x8000
#: The engine-speed word ``0xFFFF1902``: 3.125 rpm per count.
RPM_PER_SPEED_COUNT = 3.125
#: The rpm axis bytes are compared with that word shifted up by 4 (50 rpm per count).
SPEED_AXIS_SHIFT = 4
#: ``0x0756E0``: from this air quantity the second area curve is read, ``<< 4``.
FINE_CURVE_FROM = 0xFC00
FINE_CURVE_SHIFT = 4
#: ``0xFFFF193A``: at or above this the limited quantity is replaced by the pedal's own.
UNLIMITED_FROM = 0xFD50
#: ``0x0756E0``: the smallest area it asks for.
AREA_FLOOR = 0x70
#: PID 0x11 percent per throttle count above closed: counts x 100 / 321, of 255.
PID_PCT_PER_COUNT = 100.0 * 100.0 / (321.0 * 255.0)


@dataclass(frozen=True)
class ThrottleTargetTables:
    """Raw words, as the image holds them."""

    torque: Sequence[Sequence[int]]
    rpm_axis: Sequence[int]
    air_axis: Sequence[int]
    area_air_axis: Sequence[int]
    area_curve: Sequence[int]
    area_fine_air_axis: Sequence[int]
    area_fine_curve: Sequence[int]
    position_curve: Sequence[int]
    position_area_axis: Sequence[int]
    speed_multiplier: int


def torque_row(tables: ThrottleTargetTables, speed_word: int) -> list[int]:
    """The torque map's row at an engine speed, interpolated between its rows."""
    axis = [b << SPEED_AXIS_SHIFT for b in tables.rpm_axis]
    hit = search_axis(axis, require_word("speed_word", speed_word))
    assert hit is not None
    low = tables.torque[hit.index]
    if not hit.fraction_q16:
        return list(low)
    high = tables.torque[hit.index + 1]
    return [interpolate_q16(a, b, hit.fraction_q16) for a, b in zip(low, high, strict=True)]


def air_for_torque(tables: ThrottleTargetTables, speed_word: int, torque: int) -> int:
    """``0xFFFF1C36``: the air quantity the row needs for ``torque`` (unbiased)."""
    row = torque_row(tables, speed_word)
    demand = require_word("torque", torque + TORQUE_BIAS)
    return lookup_curve_q16(tables.air_axis, row, demand)


def target_position(tables: ThrottleTargetTables, speed_word: int, air: int) -> int:
    """``0xFFFF2D28``: throttle counts above closed for an air quantity."""
    if air < FINE_CURVE_FROM:
        per_volume = lookup_curve_q16(tables.area_curve, tables.area_air_axis, air)
    else:
        fine = lookup_curve_q16(tables.area_fine_curve, tables.area_fine_air_axis, air)
        per_volume = fine << FINE_CURVE_SHIFT
    scaled = ((speed_word * per_volume) >> 2) * tables.speed_multiplier
    area = min(WORD_MAX, max(AREA_FLOOR, (scaled + 0x8000) >> 16))
    return lookup_curve_q16(tables.position_area_axis, tables.position_curve, area) >> 2


def limited_throttle_pct(tables: ThrottleTargetTables, rpm: float, torque: int) -> float | None:
    """The PID 0x11 opening a torque limit allows at ``rpm``, or ``None`` where it does
    not limit the plate: the limit asks for :data:`UNLIMITED_FROM` or more."""
    speed_word = int(rpm / RPM_PER_SPEED_COUNT)
    air = air_for_torque(tables, speed_word, torque)
    if air >= UNLIMITED_FROM:
        return None
    return target_position(tables, speed_word, air) * PID_PCT_PER_COUNT
