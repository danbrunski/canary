#!/usr/bin/env python3
"""What a new load scale does to a tune, and the edits that keep the tune where it is (W12.F5).

Offline only: reads a ROM image, the vehicle's map and ``load_scale.yaml``, prints a report
and, with ``--out``, writes an edit spec for the ROM Editor. It never writes an image, never
talks to an ECU, and does not choose a scale.

Usage::

    .venv/bin/python -m tools.load_scale --profile nissan-xterra-2008 --image TUNE.OsirisROM \\
        --scale 48500 --scale 53000 --scale 60000
    .venv/bin/python -m tools.load_scale --profile nissan-xterra-2008 --image TUNE.OsirisROM \\
        --scale 53000 --move-axis fuel_targets_bfs_axis --session DRIVE_DIR --out edits.yaml

Several ``--scale`` compare them; one ``--scale`` lists every table. ``--move-axis`` moves
that load axis's breakpoints instead of its tables' cells. ``--session`` also checks every
logged engine speed and load. ``--out`` needs one scale and a path outside the checkout.

Exit status 0, or 2 when the image, the scale or a table is refused (the reason is printed).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from src.analysis.canary_program import map_of_image
from src.analysis.compare import align_pairs
from src.analysis.load_scale import (
    LOAD_SCALE_FILE,
    LoadScale,
    LoadScaleRefusalError,
    Respacing,
    TableCheck,
    TableResult,
    check_points,
    load_load_scale,
    respace,
    spec_edits,
)
from src.analysis.rom_edit_spec import parse_edit_spec
from src.analysis.rom_editor import editor_slot
from src.analysis.rom_image import load_image, sha256_hex
from src.analysis.rom_map import RomMap, load_rom_map
from src.paths import REPO_ROOT
from src.signals.pairing import PairingPolicy

try:
    from _cli import add_profile_dir_args, profile_data_or_exit  # type: ignore[import-not-found]
except ImportError:  # loaded as `tools.<name>`: repo root on path
    from tools._cli import add_profile_dir_args, profile_data_or_exit

#: How far apart a logged engine speed and base fuel schedule may be read.
PAIRING = PairingPolicy.within("250ms")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_profile_dir_args(parser, sessions_flag=None)
    parser.add_argument(
        "--image", type=Path, required=True, help="the tune: a plain image or .OsirisROM"
    )
    parser.add_argument(
        "--scale", type=int, action="append", required=True, help="a new raw scale; repeatable"
    )
    parser.add_argument(
        "--move-axis",
        action="append",
        default=[],
        metavar="AXIS_ID",
        help="move this load axis's breakpoints instead of its tables' cells; repeatable",
    )
    parser.add_argument("--session", type=Path, help="also check the points this drive logged")
    parser.add_argument("--out", type=Path, help="write the edit spec here (outside the checkout)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    return parser


def logged_points(session: Path, spec: LoadScale) -> list[tuple[float, int]]:
    """``(rpm, base fuel schedule)`` read at the same instant in a stored drive."""
    if spec.logged is None:
        raise LoadScaleRefusalError("channels_not_declared", f"{LOAD_SCALE_FILE} has no `logged`")
    pairs = align_pairs(
        session,
        spec.logged.rpm,
        spec.logged.schedule,
        policy=PAIRING,
    ).pairs
    return [(float(rpm), int(load)) for rpm, load in zip(pairs["a"], pairs["b"], strict=True)]


def _difference(found: TableCheck) -> dict[str, Any] | None:
    worst = found.worst
    if worst is None:
        return None
    return {
        "error": worst.error,
        "schedule": worst.schedule,
        "row": worst.row_label,
        "was": worst.was,
        "now": worst.now,
    }


def _table(result: TableResult) -> dict[str, Any]:
    found = result.check
    return {
        "table": result.table,
        "slot": result.slot,
        "treatment": result.treatment,
        "drives": result.drives,
        "edits": len(result.edits),
        "worst": _difference(found),
        "more_than_a_count_pct": round(100 * found.over_one_count / found.compared, 1)
        if found.compared
        else 0.0,
        "schedule_off": found.schedule_off,
        "rounding_pct": round(found.rounding_pct, 2),
        "columns": list(result.columns),
        "carried_on": [{"column": c.column, "schedule": c.schedule} for c in result.carried],
        "flag_cells": [list(c) for c in result.flag_cells],
        "moved_axis": list(result.moved_axis),
        "moved_axis_error": result.moved_axis_error,
    }


def report(
    result: Respacing, rom_map: RomMap, logged: dict[str, TableCheck] | None
) -> dict[str, Any]:
    tables = [_table(t) for t in result.tables]
    if logged is not None:
        for entry in tables:
            found = logged.get(entry["table"])
            entry["logged"] = (
                None
                if found is None
                else {
                    "points": found.compared,
                    "more_than_a_count": found.over_one_count,
                    "worst": _difference(found),
                }
            )
    edited = dict.fromkeys(e.table for e in result.edits)
    return {
        "old_scale": result.old_scale,
        "new_scale": result.new_scale,
        "columns_wider_pct": round(100 * (result.new_scale / result.old_scale - 1), 1),
        "cells_changed": len(result.edits),
        "axes_moved": sorted({e.table for e in result.axis_edits}),
        "tables": tables,
        "not_compensated": [u.model_dump() for u in result.uncompensated],
        "rom_editor_refuses": [t for t in edited if not rom_map.table(t).editable],
    }


def _where(entry: dict[str, Any]) -> str:
    worst = entry["worst"]
    if worst is not None:
        return (
            f"worst {worst['error']:+d} ({worst['was']} -> {worst['now']}) at {worst['row']}, "
            f"schedule {worst['schedule']:,}; {entry['more_than_a_count_pct']}% off by more than 1"
        )
    if entry["treatment"] == "thresholds":
        return f"limits within {entry['schedule_off']:,} of schedule"
    if entry["treatment"] in ("with_scale", "against_scale"):
        return f"values within {abs(entry['rounding_pct'])}%"
    return "unchanged"


def _print(found: dict[str, Any]) -> None:
    print(
        f"Scale {found['old_scale']:,} -> {found['new_scale']:,}: columns "
        f"{found['columns_wider_pct']}% wider, {found['cells_changed']} cells changed"
    )
    for entry in found["tables"]:
        print(f"\n{entry['table']} ({entry['treatment']}, {entry['edits']} cells)")
        print(f"  {_where(entry)}")
        if entry["moved_axis_error"] is not None and entry["edits"]:
            print(
                f"  moving its axis to {entry['moved_axis']} instead: "
                f"worst {entry['moved_axis_error']:+d}"
            )
        if entry["carried_on"]:
            at = ", ".join(f"{c['schedule']:,}" for c in entry["carried_on"])
            print(f"  columns holding today's last column, by schedule: {at}")
        if entry["flag_cells"]:
            print(
                f"  {len(entry['flag_cells'])} cells also need another flag bit, which an edit "
                "spec cannot write"
            )
        logged = entry.get("logged")
        if logged is not None:
            worst = logged["worst"]
            print(
                f"  logged: {logged['more_than_a_count']} of {logged['points']} points off by more "
                f"than 1, worst {0 if worst is None else worst['error']:+d}"
            )
    print("\nNot put back by any table:")
    for item in found["not_compensated"]:
        print(f"  {item['what']} ({item['where']}): {item['effect'].strip()}")
    if found["rom_editor_refuses"]:
        print("\nTables the ROM Editor does not take an edit to today:")
        print(f"  {', '.join(found['rom_editor_refuses'])}")


def _print_comparison(found: Sequence[dict[str, Any]]) -> None:
    names = [t["table"] for t in found[0]["tables"]]
    print("Worst difference from today, in raw counts (in brackets: moving the axis instead)")
    print(f"{'':40s}" + "".join(f"{f['new_scale']:>14,}" for f in found))
    for index, name in enumerate(names):
        cells = []
        for one in found:
            entry = one["tables"][index]
            if entry["treatment"] != "respace":
                cells.append(entry["treatment"])
                continue
            error = 0 if entry["worst"] is None else entry["worst"]["error"]
            moved = entry["moved_axis_error"]
            cells.append(f"{error:+d}" + ("" if moved is None else f" ({moved:+d})"))
        print(f"{name:40s}" + "".join(f"{c:>14s}" for c in cells))


def _write_spec(out: Path, result: Respacing, rom_map: RomMap, image: bytes, source: Path) -> None:
    resolved = out.expanduser().resolve()
    if REPO_ROOT in resolved.parents:
        raise LoadScaleRefusalError(
            "inside_checkout", f"{resolved} is in the checkout; ROM values stay out of Git"
        )
    edits = spec_edits(result, rom_map, image)
    if not edits:
        raise LoadScaleRefusalError("no_edits", "this scale is the image's own: nothing to edit")
    document = {
        "schema_version": 1,
        "base": {"file": str(source.expanduser().resolve()), "sha256": sha256_hex(image)},
        "label": f"load scale {result.old_scale} to {result.new_scale}",
        "edits": edits,
    }
    parse_edit_spec(document)
    resolved.write_text(yaml.safe_dump(document, sort_keys=False, default_flow_style=None))


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.out is not None and len(args.scale) != 1:
        raise SystemExit("refused: --out writes one scale's edits; give one --scale")
    profile_dir = profile_data_or_exit(args).directory
    try:
        image = load_image(args.image.expanduser().read_bytes(), load_rom_map(profile_dir)).image
        rom_map = map_of_image(image, profile_dir)
        spec = load_load_scale(profile_dir / LOAD_SCALE_FILE)
        slot = None if rom_map.map_slots is None else editor_slot(profile_dir)
        points = None if args.session is None else logged_points(args.session.expanduser(), spec)
        found = []
        for scale in args.scale:
            result = respace(image, rom_map, spec, scale, slot=slot, move_axes=args.move_axis)
            logged = (
                None
                if points is None
                else check_points(image, result.image, rom_map, spec, points, slot=slot)
            )
            found.append(report(result, rom_map, logged))
        if args.out is not None:
            _write_spec(args.out, result, rom_map, image, args.image)
    except (ValueError, OSError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(found, indent=2))
    elif len(found) > 1:
        _print_comparison(found)
    else:
        _print(found[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
