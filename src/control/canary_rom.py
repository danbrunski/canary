"""Make a CANary ROM that starts from a tune in the ROM library (W13.B1).

A tune written for another tuner's program cannot be tried in the ECM's RAM: that takes
CANary's own ROM (W12). This builds one around the tune's own tables, with
:mod:`src.analysis.canary_program`, and stores it beside the original.

The program in it is Nissan's, so it is never in the repository. It comes from an image
already in the library: a read of an ECM that was never tuned, or any CANary ROM.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.analysis.canary_program import (
    CanaryProgram,
    ProgramBuildError,
    build_image,
    factory_program,
    program_files_under,
    with_receiver,
)
from src.analysis.ecm_receiver import load_receiver_code
from src.analysis.ram_tables import RAM_TABLES_FILE, load_ram_tables
from src.control.rom_library import RomLibrary
from src.paths import REPO_ROOT

RECEIVER_DIR = REPO_ROOT / "firmware" / "ecm-ram-tables"


def make_canary_rom(library: RomLibrary, sha: str) -> tuple[dict[str, Any], bool]:
    """CANary's ROM with the tables of library image ``sha``, stored: ``(entry, created)``."""
    tuned = library.image(sha)
    match = library.map_for(tuned)
    if match.rom_map is None or match.reason is not None:
        raise ProgramBuildError("no_rom_map", match.reason or "no ROM map describes this image")
    recipe, spec = _recipe(library, match.calibration_id)
    program_sha, program = _program(library, spec)
    checksums = match.rom_map.checksums
    built = build_image(program, tuned, spec, checksums)
    image = with_receiver(
        built.image,
        spec,
        checksums,
        limits=load_ram_tables(recipe.parent / RAM_TABLES_FILE, match.rom_map),
        rom_map=match.rom_map,
        code=load_receiver_code(RECEIVER_DIR),
    )
    entry = library.entry(sha)
    name = entry.get("label") or entry.get("filename") or sha[:12]
    return library.add_image(
        image,
        source="canary_rom",
        label=f"{Path(str(name)).stem if entry.get('label') is None else name} (CANary ROM)",
        made_from={"tables_sha256": sha, "program_sha256": program_sha},
    )


def _recipe(library: RomLibrary, calibration_id: str | None) -> tuple[Path, CanaryProgram]:
    for path, spec in program_files_under(library.profiles_root):
        ids = spec.calibration.calibration_id
        if calibration_id == ids.value:
            raise ProgramBuildError("already_canary", "this image is CANary's ROM already")
        if calibration_id == ids.was:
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
