"""The torque cap as a throttle ceiling, checked at every operating point (E09.5).

A tune's torque cap does not change what the ECM fuels at an operating point; it changes
which points the throttle can reach. So the simulator does not call an edit to it an
unknown byte. It computes each ROM's highest throttle opening at a point's rpm from the
ROM's own tables (:mod:`src.decode.throttle_target`) and withholds a point the ROM could
not have reached (:data:`ABOVE_TORQUE_CAP`), the way it treats the rev limiter.

The cap acts while the estimated gear ratio is at or above a threshold word, and a point
states no gear. A cap in every gear is checked; one that acts in some gears only is
named in the result (:func:`cap_statement`) and never withholds a point.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final, Literal

from src.analysis.ecu_application import ApplicationModel
from src.analysis.rom_map import DTYPE_BYTES, RomMap
from src.decode.throttle_target import ThrottleTargetTables, limited_throttle_pct

CAP_TABLE: Final = "first_gear_torque_cap"
THRESHOLD_TABLE: Final = "first_gear_ratio_threshold"
#: The reason a point carries where its throttle is above what a ROM's cap allows. It
#: names no node, so it reaches every output: the point does not exist on that ROM.
ABOVE_TORQUE_CAP: Final = "throttle:above_torque_cap"
#: How far a real plate sits above the computed target. The ECM adds the idle-air area
#: after the target; 93 steady reads held at the cap on 2026-12-26 (2,150-3,140 rpm)
#: read +0.66 points over it, sd 0.31, at most +1.35.
HOLD_MARGIN_PCT: Final = 2.0
#: The span the ratio estimate is clamped to (x 1/1024; the high end is cal 0x924A): a
#: threshold at or below the low end always holds the cap, one above the high end never.
RATIO_CLAMP: Final = (748, 4696)

#: ThrottleTargetTables' fields and the rom_map table each is read from.
_TABLES: Final = {
    "torque": "engine_torque_map",
    "rpm_axis": "engine_torque_rpm_axis",
    "air_axis": "engine_torque_air_axis",
    "area_air_axis": "target_area_air_axis",
    "area_curve": "target_area_curve",
    "area_fine_air_axis": "target_area_fine_air_axis",
    "area_fine_curve": "target_area_fine_curve",
    "position_curve": "throttle_area_curve",
    "position_area_axis": "throttle_area_axis",
    "speed_multiplier": "fill_rpm_multiplier",
}

Gears = Literal["every_gear", "some_gears", "no_gear"]


@dataclass(frozen=True)
class TorqueCap:
    """One ROM's cap, with the tables that turn it into an opening."""

    torque: int
    ratio_threshold: int
    tables: ThrottleTargetTables

    @property
    def gears(self) -> Gears:
        if self.ratio_threshold <= RATIO_CLAMP[0]:
            return "every_gear"
        return "some_gears" if self.ratio_threshold <= RATIO_CLAMP[1] else "no_gear"

    def ceiling_pct(self, rpm: float) -> float | None:
        """The PID 0x11 opening the cap allows at ``rpm`` while it acts; ``None``
        where it does not limit the plate."""
        return limited_throttle_pct(self.tables, rpm, self.torque)

    def holds_out(self, rpm: float, throttle_pct: float) -> bool:
        """Whether this ROM could not have reached the stated opening."""
        if self.gears != "every_gear":
            return False
        ceiling = self.ceiling_pct(rpm)
        return ceiling is not None and throttle_pct > ceiling + HOLD_MARGIN_PCT


def _cells(image: bytes, rom_map: RomMap, table_id: str, slot: int) -> list[int]:
    table = rom_map.table(table_id)
    at = rom_map.table_address(table, None if table.slot_offset is None else slot)
    width = DTYPE_BYTES[table.dtype]
    raw = image[at : at + table.size]
    return [int.from_bytes(raw[k : k + width], "big") for k in range(0, len(raw), width)]


def torque_cap(
    image: bytes, rom_map: RomMap, model: ApplicationModel, slot: int
) -> TorqueCap | None:
    """This ROM's cap, or ``None`` where the model names no cap checked here."""
    mine = f"{__name__}.{torque_cap.__name__}"
    if not any(o.checked_by == mine for o in model.overrides):
        return None
    fields: dict[str, Any] = {f: _cells(image, rom_map, t, slot) for f, t in _TABLES.items()}
    cols = rom_map.table(_TABLES["torque"]).cols
    flat = fields["torque"]
    fields["torque"] = [flat[k : k + cols] for k in range(0, len(flat), cols)]
    (fields["speed_multiplier"],) = fields["speed_multiplier"]
    (torque,) = _cells(image, rom_map, CAP_TABLE, slot)
    (threshold,) = _cells(image, rom_map, THRESHOLD_TABLE, slot)
    return TorqueCap(torque, threshold, ThrottleTargetTables(**fields))


def ceiling_rows(
    base: TorqueCap | None, candidate: TorqueCap | None, rpms: Iterable[float]
) -> list[dict[str, float | None]]:
    """Each ROM's ceiling by rpm, for a report. ``None``: the plate may open fully."""

    def at(cap: TorqueCap | None, rpm: float) -> float | None:
        if cap is None or cap.gears == "no_gear":
            return None
        ceiling = cap.ceiling_pct(rpm)
        return None if ceiling is None else round(ceiling, 1)

    return [{"rpm": r, "base": at(base, r), "candidate": at(candidate, r)} for r in rpms]


def cap_statement(base: TorqueCap | None, candidate: TorqueCap | None) -> str | None:
    """What a result states when the two ROMs' caps differ."""
    if base is None or candidate is None or base == candidate:
        return None
    text = (
        "torque cap differs between the ROMs: it moves which points the throttle can reach, "
        "never what the ECM fuels at one"
    )
    if "some_gears" in (base.gears, candidate.gears):
        text += "; a cap that acts in some gears only is not checked, since a point states no gear"
    return text
