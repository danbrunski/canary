"""Which map slot this vehicle's ROM editor edits and simulates.

Apart from :mod:`src.analysis.rom_editor` because the ROM library needs it too, and
the library loads before the daemon records anything: through the editor it brought
in the whole simulator, 0.5 s of a Pi's cold start (D03.46).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.analysis.fuel_comp_inputs import FUEL_COMP_FILE, load_fuel_comp_declaration

#: The slot the editor edits on a vehicle that declares none (no
#: ``fuel_comp_fit.yaml``, so it cannot simulate: a design reads the
#: declaration): the one the ECM runs after a cold boot. A vehicle that declares
#: a ``map_slot`` edits and simulates that one (:func:`editor_slot`).
SIM_SLOT = 1


def declared_slot(profile_dir: Path) -> int | None:
    """The map slot the vehicle's ``fuel_comp_fit.yaml`` declares the ECM runs,
    or None when it declares none."""
    profile_dir = Path(profile_dir)
    if not (profile_dir / FUEL_COMP_FILE).is_file():
        return None
    return load_fuel_comp_declaration(profile_dir).program.map_slot


def editor_slot(profile_dir: Path) -> int:
    """The slot the editor edits, previews and simulates: the declared one
    (:func:`declared_slot`, the slot ``tools/rom_sim.py`` runs too), else
    :data:`SIM_SLOT` on a vehicle that declares none and so cannot simulate."""
    declared = declared_slot(profile_dir)
    return SIM_SLOT if declared is None else declared


def with_sim_slot(tables: list[dict[str, Any]], slot: int) -> list[dict[str, Any]]:
    """``tables`` (:func:`~src.analysis.rom_image.table_values` entries), each
    carrying ``sim_slot``: the slot this vehicle's editor edits and simulator
    runs (:func:`editor_slot`). The page compares a copy's ``slot`` with it, so
    it never holds a slot of its own to disagree with the server's."""
    return [{**table, "sim_slot": slot} for table in tables]


__all__ = ["SIM_SLOT", "declared_slot", "editor_slot", "with_sim_slot"]
