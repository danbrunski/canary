"""Make a CANary ROM that starts from a tune in the ROM library (W13.B1).

A tune written for another program, another tuner's or Nissan's own, cannot be tried in the
ECM's RAM: that takes CANary's own ROM (W12). This builds one around the tune's own tables, with
:mod:`src.analysis.canary_program`, and stores it beside the original.

The program in it is Nissan's, so it is never in the repository. It comes from an image
already in the library: a read of an ECM that was never tuned, or any CANary ROM.

A CANary ROM from another version of CANary is made again the same way: its own tables,
with the receiver this version talks to.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, TypedDict

from src.analysis.canary_program import (
    CanaryProgram,
    ProgramBuildError,
    build_image,
    factory_program,
    program_files_under,
    with_current_receiver,
    with_receiver,
)
from src.analysis.ecm_receiver import ReceiverCode, receiver_code
from src.analysis.ram_tables import RAM_TABLES_FILE, RamTables
from src.analysis.rom_map import RomMap
from src.control.rom_library import RomLibrary
from src.yaml_load import load_yaml_model

_SUFFIX = " (CANary ROM)"


class _Parts(TypedDict):
    limits: RamTables
    rom_map: RomMap
    code: ReceiverCode


def make_canary_rom(library: RomLibrary, sha: str) -> tuple[dict[str, Any], bool]:
    """CANary's ROM with the tables of library image ``sha``, stored: ``(entry, created)``."""
    tuned = library.image(sha)
    match = library.map_for(tuned)
    if match.rom_map is None or match.reason is not None:
        raise ProgramBuildError("no_rom_map", match.reason or "no ROM map describes this image")
    recipe, spec = _recipe(library, match.calibration_id)
    checksums = match.rom_map.checksums
    parts: _Parts = {
        "limits": load_yaml_model(recipe.parent / RAM_TABLES_FILE, RamTables).model,
        "rom_map": match.rom_map,
        "code": receiver_code(spec.receiver),
    }
    entry = library.entry(sha)
    # What an image this one comes from did not keep, this one does not have either.
    note = entry["note"]
    if match.calibration_id == spec.calibration.calibration_id.value:
        program_sha = sha
        image = with_current_receiver(tuned, spec, checksums, **parts)
        if image == tuned:
            raise ProgramBuildError("already_canary", "this image is CANary's ROM already")
    else:
        program_sha, program = _program(library, spec)
        built = build_image(program, tuned, spec, checksums)
        image = with_receiver(built.image, spec, checksums, **parts)
        note = " ".join(built.notes) or None
    name = entry.get("label") or Path(entry.get("filename") or sha[:12]).stem
    return library.add_image(
        image,
        source="canary_rom",
        label=f"{str(name).removesuffix(_SUFFIX)}{_SUFFIX}",
        made_from={"tables_sha256": sha, "program_sha256": program_sha},
        note=note,
    )


def _recipe(library: RomLibrary, calibration_id: str | None) -> tuple[Path, CanaryProgram]:
    """The recipe that made this image, or the first that starts from a tune like it."""
    recipes = program_files_under(library.profiles_root)
    for side in ("value", "was"):
        for path, spec in recipes:
            if calibration_id == getattr(spec.calibration.calibration_id, side):
                return path, spec
    raise ProgramBuildError(
        "no_recipe", f"CANary has no ROM of its own for calibration {calibration_id}"
    )


def _program(library: RomLibrary, spec: CanaryProgram) -> tuple[str, bytes]:
    """The factory program, from the first library image that has it."""
    for entry in library.entries():
        try:
            return entry["sha256"], factory_program(library.image(entry["sha256"]), spec)
        except ProgramBuildError:
            continue
    raise ProgramBuildError(
        "no_program",
        "the ROM library has no image with Nissan's own program for this ECM. Add any CANary "
        "ROM, or a read of an ECM that was never tuned",
    )


__all__ = ["make_canary_rom"]
