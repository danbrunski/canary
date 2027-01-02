#!/usr/bin/env python3
"""Build CANary's own ROM: a factory program, the truck's calibration, our receiver (W12).

Offline only: reads two images, checks both against the recipe, and writes one new
image outside the checkout. Nothing here talks to the ECU; flashing is W10, with its
own rules. The recipe and every refusal are :mod:`src.analysis.canary_program`.

Usage::

    .venv/bin/python -m tools.build_canary_program \\
        --recipe data/platforms/<id>/canary_program.yaml --rom-map data/<slug> \\
        --factory <unpatched ECU read> --tuned <image the truck runs> --out <dir>

Plain images and ``.OsirisROM`` files are both accepted. ``--tuned`` may also be a CANary ROM
of another version: a recipe beside the one asked for. The receiver's limits are the
``ram_tables.yaml`` beside the recipe. Prints what was built as JSON.
Exit status 0 when an image was written, 1 when it was refused.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from src.analysis.canary_program import (
    CanaryProgram,
    ProgramBuildError,
    as_factory_tune,
    build_image,
    load_canary_program,
    with_receiver,
)
from src.analysis.ecm_receiver import ReceiverError, receiver_code
from src.analysis.ram_tables import RAM_TABLES_FILE, load_ram_tables
from src.analysis.rom_image import ImageFormatError, load_image
from src.analysis.rom_map import RomMap, load_rom_map
from src.paths import REPO_ROOT
from src.vehicle.platforms import CANARY_PROGRAM_FILES


def _args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--recipe", type=Path, required=True, help="canary_program*.yaml")
    parser.add_argument(
        "--rom-map", type=Path, required=True, help="profile directory whose rom_map.yaml applies"
    )
    parser.add_argument("--factory", type=Path, required=True, help="read of an unpatched ECU")
    parser.add_argument("--tuned", type=Path, required=True, help="the image the truck runs")
    parser.add_argument("--out", type=Path, required=True, help="directory outside the checkout")
    return parser.parse_args(argv)


def _from_another_version(tuned: bytes, recipe: CanaryProgram, args: argparse.Namespace) -> bytes:
    """``tuned``, or its tune when a recipe beside this one made it into a CANary ROM."""
    rom_map: RomMap = load_rom_map(args.rom_map)
    for path in sorted(args.recipe.parent.glob(CANARY_PROGRAM_FILES)):
        other = load_canary_program(path)
        ids = other.calibration.calibration_id
        held = {tuned[at : at + len(ids.value)] for at in ids.addresses}
        if ids.value != recipe.calibration.calibration_id.value and held == {ids.value.encode()}:
            return as_factory_tune(tuned, other, rom_map.checksums)
    return tuned


def main(argv: list[str] | None = None) -> int:
    args = _args(argv)
    out = args.out.resolve()
    if out == REPO_ROOT or REPO_ROOT in out.parents:
        print(f"refused: {out} is in the checkout; images never go into Git", file=sys.stderr)
        return 1
    rom_map = load_rom_map(args.rom_map)
    try:
        factory, tuned = (
            load_image(path.read_bytes(), rom_map).image for path in (args.factory, args.tuned)
        )
        recipe = load_canary_program(args.recipe)
        tuned = _from_another_version(tuned, recipe, args)
        built = build_image(factory, tuned, recipe, rom_map.checksums)
        image = with_receiver(
            built.image,
            recipe,
            rom_map.checksums,
            limits=load_ram_tables(args.recipe.parent / RAM_TABLES_FILE, rom_map),
            rom_map=rom_map,
            code=receiver_code(recipe.receiver),
        )
    except (OSError, ImageFormatError, ProgramBuildError, ReceiverError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    out.mkdir(parents=True, exist_ok=True)
    sha256 = hashlib.sha256(image).hexdigest()
    path = out / f"canary-{sha256[:12]}.bin"
    path.write_bytes(image)
    about = {"path": str(path), "sha256": sha256, "before_the_receiver": built.summary()}
    print(json.dumps(about, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
