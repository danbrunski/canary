#!/usr/bin/env python3
"""E08.5: edit a ROM, simulate it, see the effect with its uncertainty.

Offline only: reads ROM images, stored sessions and the vehicle profile,
prints JSON, and writes artifacts under a caller-given ``--out`` that is never
inside the checkout (``inside_checkout``: images, designs and traces stay out
of Git). Nothing here talks to the ECU, and no image is copied anywhere.

What it loads and compares (the kit, slot, base and candidate, the comparison
and its trace, the paired scenario and its learned state) is library code the
ROM Editor shares: ``src.analysis.rom_sim_world`` and
``src.analysis.rom_editor`` (R30.5). This file keeps the arguments and their
refusals, the output policy and its own result document.

Subcommands::

    design drives  pre-change drives -> a frozen, hashed point design (E08.2)
    design grid    a stated rpm x load grid -> the same kind of design
    inspect        the resolved cell edits (old -> new raw, +/- %), what
                   compare_roms says they reach, and the lever and what
                   blocks a number (rom_levers); runs nothing
    run            a paired Monte Carlo over a design -> result.json,
                   traces.parquet (a ``_sim-*`` session) and report.html

Usage::

    .venv/bin/python -m tools.rom_sim design drives --profile nissan-xterra-2008 \\
        --base-revision ZS44A-20260920 --sessions _capture-tuning-2026-09-23T142926 \\
        --sessions-root ~/canary-data/sessions/nissan-xterra-2008 \\
        --battery-v-when-unmeasured 14.0 --rom-dir "<ROM dir>" --out <scratch>/designs
    .venv/bin/python -m tools.rom_sim inspect --profile nissan-xterra-2008 --edits spec.yaml \\
        --rom-dir "<ROM dir>"
    .venv/bin/python -m tools.rom_sim run --profile nissan-xterra-2008 --base \\
        --revision ZS44A-20260920 \\
        --candidate-rom <edited.OsirisROM> --design <scratch>/designs/<sha> \\
        --draws 200 --seed 1 --stft-pct 0 --ltft-pct 0 --candidate-events ecu_reflash \\
        --rom-dir "<ROM dir>" --out <scratch>/run

ROM directories come from ``--rom-dir`` (repeatable) or ``$CANARY_ROM_DIRS``;
the base is a ``tune_revisions.yaml`` revision found there (``--revision``)
or a file with its plain-image sha256 (``--rom`` and ``--sha256``). ``--base``
is an optional marker that reads well beside ``--candidate-rom``; it changes
nothing. The candidate is an edit spec (``--edits``, E08.1) or an already
edited image (``--candidate-rom``, e.g. saved from UpRev).

What it makes impossible rather than documented:

- **Nothing the result depends on has a default.** ``--draws``, ``--seed``,
  ``--battery-v-when-unmeasured`` (when a drive needs it), the whole grid
  environment, and the learned trims and
  candidate events a run starts from (``--stft-pct``, ``--ltft-pct``,
  ``--candidate-events``; ``none`` is a stated answer) are refused when
  missing: ``argument_missing``, or the library's own ``environment_unstated``
  / ``battery_v_unstated`` naming what is absent. The ROM-file route to a
  candidate may state ``--candidate-events none`` but never leaves it out.
- **A refusal is data.** Every refusal prints ``{"refused": <reason>,
  "message": ...}`` on stdout and exits 2, whichever module raised it.
- **A run cannot be written into the checkout** (``inside_checkout``), and a
  run refuses a design built on another image (``design_revision_mismatch``).
- **The report and the result agree.** ``report.html`` is rendered from the
  cell table embedded in ``result.json`` plus the run facts and the ignition
  timing block it records, so ``render_report(result['cell_table'],
  run=result['run'], timing=result['ignition_timing'])`` rebuilds it.
"""

from __future__ import annotations

import argparse
import json
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, get_args

import pandas as pd
from pydantic import ValidationError

from src.analysis.ecu_application import ApplicationModelRefusalError, OverrideRegime
from src.analysis.fuel_comp_rom import (
    ROM_DIRS_ENV,
    FuelCompRomRefusalError,
    rom_dirs_from_env,
)
from src.analysis.fuel_plant import FuelPlantRefusalError, plant_qualification
from src.analysis.paired_scenarios import LearnedState
from src.analysis.rom_edit_spec import BaseImage, BaseRef, Edit, EditSpec
from src.analysis.rom_editor import (
    LEARNED_HELD,
    LTFT_LIMIT,
    SLOT_SOURCE,
    STFT_LIMIT,
    cli_learned,
    learned_state,
    simulate_cells,
)
from src.analysis.rom_effects import Candidate, RomEffectRefusalError
from src.analysis.rom_levers import claim_line, classify_edit
from src.analysis.rom_sim_world import SimWorld, load_spec
from src.analysis.sim_cells import TOOL_VERSION as CELLS_TOOL_VERSION
from src.analysis.sim_contract import SimulationRefusalError
from src.analysis.sim_design import (
    SimDesign,
    SimDesignRefusalError,
    build_drive_design,
    build_grid_design,
    load_design,
    require_base,
    summary,
    write_design,
)
from src.analysis.sim_montecarlo import TOOL_VERSION as MONTECARLO_TOOL_VERSION
from src.analysis.sim_report import TOOL_VERSION as REPORT_TOOL_VERSION
from src.analysis.sim_report import render_report
from src.analysis.sim_timing import TimingState, ignition_timing_block
from src.analysis.torque_cap import cap_statement, ceiling_rows, torque_cap
from src.analysis.torque_plant import load_torque_plant
from src.analysis.tune_sweep import CellSweep, SweepSettings, read_points, sweep
from src.analysis.twin_runner import resolve_image
from src.paths import REPO_ROOT

try:
    from _cli import (  # type: ignore[import-not-found]
        ProfileData,
        ProfileDataError,
        add_profile_dir_args,
        load_profile_data,
    )
except ImportError:  # loaded as `tools.<name>`: repo root on path
    from tools._cli import ProfileData, ProfileDataError, add_profile_dir_args, load_profile_data

TOOL = "rom_sim"
#: Bump when the result file's shape or meaning changes. 2: runs the
#: simulator's declared plant (sim_kit.yaml, fuel-mv-2) by default, with that
#: plant's own uncertainty declaration (E08.11).
#: 3: an ``ignition_timing`` block (E09.7): ECU-side timing per trim cell and
#: per design point, given a stated HI DET latch and knock-control state.
#: 4: 0xFFFF27C6 computed per ROM (a K / Fuel Comp change and an edit to its
#: tables give a timing change, a range across the swept 0xFFFF1B24), 279A
#: held only where justified, fallback with HI DET clear refused (E09.7 part B).
#: 5: a caveat (closed-loop trim, short pulse, unread battery voltage, a regime)
#: no longer makes an output unsupported (operator, 2026-12-27).
TOOL_VERSION = "5"

RESULT_JSON = "result.json"
TRACES_PARQUET = "traces.parquet"
REPORT_HTML = "report.html"

# The learned state's source (``rom_editor.LEARNED_SOURCES["cli"]``: it names
# no recording), what a run holds besides the two trims
# (``rom_editor.LEARNED_HELD``) and the slot source (``rom_editor.SLOT_SOURCE``)
# are the library's, one copy each beside the ROM Editor's (R30.5).

GRIDS = ("fuel_comp", "target_afr")
#: The source a command-line timing state carries.
TIMING_SOURCE = "cli: stated by --high-det and --knock-control"


class CliRefusalError(ValueError):
    """An argument the tool needs and was not given; ``reason`` names why."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"{reason}: {message}")
        self.reason = reason
        self.message = message


#: Every refusal the library layers raise. Each carries a stable ``reason``.
_REFUSALS: tuple[type[Exception], ...] = (
    CliRefusalError,
    RomEffectRefusalError,
    SimulationRefusalError,
    SimDesignRefusalError,
    FuelCompRomRefusalError,
    FuelPlantRefusalError,
    ApplicationModelRefusalError,
)


# -- arguments -----------------------------------------------------------------------------


def _need(args: argparse.Namespace, *names: str) -> None:
    """Refuse (``argument_missing``) an argument the result depends on and the
    caller did not state. argparse is left permissive so the refusal is data."""
    missing = [f"--{n.replace('_', '-')}" for n in names if getattr(args, n) is None]
    if missing:
        raise CliRefusalError(
            "argument_missing",
            f"{' '.join(missing)} must be stated: the result depends on it and it has no default",
        )


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _out_dir(out: Path | None, rom_dirs: Sequence[Path] = ()) -> Path:
    """``--out``, resolved, and refused inside (or around) the checkout or any
    ROM directory (``--rom-dir`` and ``$CANARY_ROM_DIRS``): artifacts never sit
    where real images are kept, as ``write_candidate`` refuses."""
    if out is None:
        raise CliRefusalError("argument_missing", "--out must be stated")
    resolved = Path(out).expanduser().resolve()
    if _inside(resolved, REPO_ROOT) or _inside(REPO_ROOT, resolved):
        raise RomEffectRefusalError(
            "inside_checkout", f"{resolved} is in the checkout; artifacts stay out of Git"
        )
    for directory in rom_dirs:
        library = Path(directory).expanduser().resolve()
        if _inside(resolved, library) or _inside(library, resolved):
            raise RomEffectRefusalError(
                "inside_rom_library",
                f"{resolved} overlaps the ROM directory {library}; simulation artifacts stay "
                "apart from real images",
            )
    return resolved


def _data(args: argparse.Namespace) -> ProfileData:
    """The vehicle ``--profile`` (a slug) names: its ``data/<slug>/`` directory, and
    the sessions root when ``--sessions-root`` or ``--config`` gave one (R30.4)."""
    try:
        return load_profile_data(args)
    except ProfileDataError as exc:
        raise CliRefusalError("profile_not_found", str(exc)) from exc


def _profile(args: argparse.Namespace) -> Path:
    return Path(_data(args).directory)


def _rom_dirs(args: argparse.Namespace) -> list[Path]:
    return [Path(d).expanduser() for d in args.rom_dir] if args.rom_dir else rom_dirs_from_env()


def _all_rom_dirs(args: argparse.Namespace) -> list[Path]:
    """Every ROM directory the caller names, by flag and by environment: the
    places ``--out`` must stay out of."""
    flagged = [Path(d).expanduser() for d in args.rom_dir or []]
    return [*flagged, *rom_dirs_from_env()]


def _session_path(name: str, data: ProfileData) -> Path:
    """A path (absolute, or with a separator) is itself; a bare name is under the
    sessions root (``--sessions-root``, else ``--config``'s storage path)."""
    as_path = Path(name).expanduser()
    if as_path.is_absolute() or len(as_path.parts) > 1:
        return as_path
    try:
        return Path(data.require_sessions_root()) / name
    except ProfileDataError as exc:
        raise CliRefusalError(
            "sessions_root_unstated", f"{name} is a bare session name: {exc}"
        ) from exc


def _json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, indent=2, sort_keys=True, default=str, allow_nan=False)


def _add_common(parser: argparse.ArgumentParser, *, sessions: bool = False) -> None:
    add_profile_dir_args(
        parser,
        sessions_flag="--sessions-root" if sessions else None,
        sessions_help="where bare session names are found (default: --config's storage path)",
    )
    parser.add_argument(
        "--rom-dir",
        type=Path,
        action="append",
        default=None,
        help=f"directory holding the registry's rom_file names, repeatable (else ${ROM_DIRS_ENV})",
    )
    parser.add_argument(
        "--plant-version",
        default=None,
        help="a frozen plant declaration among the profile's fuel_plant*.yaml that "
        "sim_kit.yaml lists an uncertainty declaration for (default: the simulator's "
        "declared plant, sim_kit.yaml's plant_version; designs default to it too)",
    )


def _add_timing(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group(
        "ignition timing (E09.7)",
        "the ECU-side timing output needs both; an edit that changes a timing trim refuses "
        "without them (nothing reads the HI DET latch, so there is no default)",
    )
    group.add_argument(
        "--high-det",
        choices=("set", "clear"),
        help="0xFFFF283F bit 6 (UpRev's HI DET): set, warm timing reads trim B",
    )
    group.add_argument(
        "--knock-control",
        choices=("active", "fallback"),
        help="fallback: the knock-sensor fallback (0xFFFF479D bit 7); it sets HI DET in states "
        "2-4 of 0x027CC4 ([inferred] engine running), so fallback with --high-det clear is "
        "refused (high_det_forced_by_ks_fault)",
    )


def _add_candidate(parser: argparse.ArgumentParser) -> None:
    base = parser.add_argument_group(
        "base image",
        "the image the edit starts from: --revision, or --rom with --sha256. With --edits and "
        "none of these, the spec's own base is used; a base that is not the spec's is "
        "base_mismatch.",
    )
    base.add_argument(
        "--base", action="store_true", help="optional marker: --revision/--rom name the base"
    )
    base.add_argument("--revision", help="a tune_revisions.yaml revision, found in the ROM dirs")
    base.add_argument("--rom", type=Path, help="a base image file (.OsirisROM or plain)")
    base.add_argument("--sha256", help="the plain-image sha256 of --rom (required with it)")
    cand = parser.add_argument_group("candidate (exactly one)")
    cand.add_argument("--edits", type=Path, help="an edit spec (E08.1 YAML)")
    cand.add_argument(
        "--candidate-rom", type=Path, help="an already edited image (e.g. saved from UpRev)"
    )


# -- resolution ----------------------------------------------------------------------------


@dataclass(frozen=True)
class _World:
    """What a subcommand resolves from its arguments: the library's
    :class:`~src.analysis.rom_sim_world.SimWorld` (kit, slot, resolver), the
    edit spec when one is given, the base and the candidate."""

    sim: SimWorld
    spec: EditSpec | None
    base: BaseImage
    candidate: Candidate


def _world(args: argparse.Namespace) -> _World:
    """Load the world, refusing in the order the arguments are read: the
    profile, the kit, then which candidate, the spec, the base, the candidate."""
    sim = SimWorld.load(_profile(args), plant_version=args.plant_version, rom_dirs=_rom_dirs(args))
    if (args.edits is None) == (args.candidate_rom is None):
        raise CliRefusalError(
            "candidate_unstated",
            "give exactly one of --edits (an edit spec) and --candidate-rom (an edited image)",
        )
    spec: EditSpec | None = None
    spec_dir = Path.cwd()
    if args.edits is not None:
        spec = load_spec(args.edits)
        spec_dir = Path(args.edits).resolve().parent
    base = sim.load_base(_base_ref(args, spec), spec_dir=spec_dir)
    candidate = sim.candidate(base, spec=spec, candidate_rom=args.candidate_rom)
    return _World(sim=sim, spec=spec, base=base, candidate=candidate)


def _base_ref(args: argparse.Namespace, spec: EditSpec | None) -> BaseRef:
    if args.revision is not None and args.rom is not None:
        raise CliRefusalError("base_ambiguous", "give --revision or --rom, not both")
    if args.rom is not None:
        if args.sha256 is None:
            raise CliRefusalError(
                "argument_missing", "--rom needs --sha256, the plain image's hash"
            )
        return BaseRef(file=str(Path(args.rom).expanduser().resolve()), sha256=args.sha256)
    if args.sha256 is not None:
        raise CliRefusalError("argument_missing", "--sha256 goes with --rom")
    if args.revision is not None:
        return BaseRef(revision=args.revision)
    if spec is not None:
        return spec.base
    raise CliRefusalError(
        "base_unstated", "give --revision R or --rom PATH --sha256 H (a spec names its own)"
    )


# -- design ---------------------------------------------------------------------------------


def _design_payload(command: str, design: SimDesign, directory: Path) -> dict[str, Any]:
    return {
        "command": command,
        "directory": str(directory),
        "sha256": design.sha256(),
        "summary": summary(design),
        "assumptions": design.assumptions,
    }


def cmd_design_drives(args: argparse.Namespace) -> dict[str, Any]:
    _need(args, "base_revision", "sessions", "out")
    out = _out_dir(args.out, _all_rom_dirs(args))
    data = _data(args)
    design = build_drive_design(
        [_session_path(name, data) for name in args.sessions],
        data.directory,
        args.base_revision,
        rom_dirs=_rom_dirs(args),
        plant_version=args.plant_version,
        battery_v_when_unmeasured=args.battery_v_when_unmeasured,
    )
    return _design_payload("design drives", design, write_design(design, out))


def cmd_design_grid(args: argparse.Namespace) -> dict[str, Any]:
    _need(args, "base_revision", "rpm_edges", "load_edges", "out")
    out = _out_dir(args.out, _all_rom_dirs(args))
    rail: float | str | None = args.rail_kpa
    if isinstance(rail, str) and rail != "working_assumption":
        try:
            rail = float(rail)
        except ValueError as exc:
            raise CliRefusalError(
                "rail_kpa_invalid", f"--rail-kpa is a number or working_assumption, not {rail!r}"
            ) from exc
    design = build_grid_design(
        args.rpm_edges,
        args.load_edges,
        profile_dir=_profile(args),
        base_revision=args.base_revision,
        load_basis=args.load_basis,
        baro_kpa=args.baro_kpa,
        iat_c=args.iat_c,
        coolant_c=args.coolant_c,
        battery_v=args.battery_v,
        rail_kpa=rail,  # type: ignore[arg-type]
        throttle_pct=args.throttle_pct,
        pedal_flag=args.pedal_flag,
        plant_version=args.plant_version,
    )
    return _design_payload("design grid", design, write_design(design, out))


# -- inspect --------------------------------------------------------------------------------


def _cell_rows(world: _World) -> list[dict[str, Any]]:
    """The changed cells, old -> new raw with the change in percent of the old
    value. A masked cell (the timing trims' flag bit) is judged on the bits
    that carry the value, as the ECM reads it."""
    rows: list[dict[str, Any]] = []
    for cell in world.candidate.provenance["cells"]:
        decode = world.sim.kit.rom_map.table(cell["table"]).decode
        mask = None if decode is None else decode.mask
        old, new = int(cell["old"]), int(cell["new"])
        old_v, new_v = (old, new) if mask is None else (old & mask, new & mask)
        rows.append(
            {
                "table": cell["table"],
                "slot": cell["slot"],
                "row": cell["row"],
                "col": cell["col"],
                "address": cell["address"],
                "old": old,
                "new": new,
                "delta_raw": new - old,
                "mask": mask,
                "pct": None if old_v == 0 else round((new_v - old_v) / old_v * 100.0, 6),
            }
        )
    return rows


# -- ignition timing (E09.7) ----------------------------------------------------------------


def _timing_state(args: argparse.Namespace) -> TimingState | None:
    """The stated HI DET latch and knock-control state, both or neither."""
    given = (args.high_det, args.knock_control)
    if given == (None, None):
        return None
    if None in given:
        raise CliRefusalError(
            "timing_state_incomplete", "--high-det and --knock-control go together"
        )
    return TimingState(
        high_det=args.high_det == "set", knock_control=args.knock_control, source=TIMING_SOURCE
    )


#: The engine speeds the inspect report gives the throttle ceiling at.
CEILING_RPMS = tuple(range(1600, 6001, 400))


def _throttle_ceiling(world: _World) -> dict[str, Any] | None:
    """The torque cap of each ROM as the highest throttle opening it allows, by
    rpm (``None`` in a row: no limit there). ``None`` where the caps are equal."""
    kit, slot = world.sim.kit, world.sim.slot
    base, candidate = (
        torque_cap(rom.image, kit.rom_map, kit.model, slot) for rom in (world.base, world.candidate)
    )
    statement = cap_statement(base, candidate)
    if statement is None or base is None or candidate is None:
        return None
    return {
        "units": "PID 0x11 percent; the real plate sits about 0.7 points above",
        "acts_in": {"base": base.gears, "candidate": candidate.gears},
        "rows": ceiling_rows(base, candidate, CEILING_RPMS),
        "statement": statement,
    }


def cmd_inspect(args: argparse.Namespace) -> dict[str, Any]:
    world = _world(args)
    sim, base, candidate = world.sim, world.base, world.candidate
    prov = candidate.provenance
    cells = _cell_rows(world)
    # The lever and what blocks a number: classified once, in
    # src.analysis.rom_levers, on the report a run would use. The ROM Editor
    # shows the same ``messages`` (E09.14).
    levers = classify_edit(
        sim.compare(base, candidate, in_mode=True),
        rom_map=sim.kit.rom_map,
        model=sim.kit.model,
        contract=sim.kit.contract,
        qualification=plant_qualification(sim.kit.plant),
        regime=args.regime,
        cells=prov["cells"],
    )
    return {
        "command": "inspect",
        "ran": "nothing: no design, no draws, no plant",
        "label": prov["label"],
        "route": prov["route"],
        "base": prov["base"],
        "candidate_sha256": prov["candidate_sha256"],
        "spec_sha256": prov["spec_sha256"],
        "edits": prov["spec_edits"],
        "candidate_file": prov["candidate_file"],
        "cells_changed": len(cells),
        "cells": cells,
        "ranges": prov["ranges"],
        "reached": sim.trace(base, candidate, in_mode=False),
        "in_run_mode": sim.trace(base, candidate, in_mode=True),
        "levers": levers.to_dict(),
        "throttle_ceiling": _throttle_ceiling(world),
        "ignition_timing": ignition_timing_block(
            sim.kit,
            base.image,
            candidate.image,
            _timing_state(args),
            slot=sim.slot,
            coolant_c=args.timing_coolant_c,
            all_cells=False,
        ),
    }


# -- run ------------------------------------------------------------------------------------


def _selector_text(edit: Edit) -> str:
    """The selector as the operator wrote it (a long cell list is counted)."""
    if edit.cells is not None:
        listed = [list(c) for c in edit.cells]
        return (
            f"cells {json.dumps(listed)}" if len(listed) <= 12 else f"cells ({len(listed)} listed)"
        )
    if edit.region is not None:
        bounds = edit.region.bounds()
        parts = [
            f"{axis} {lo:g}..{hi:g} {edit.region.units[axis]}" for axis, (lo, hi) in bounds.items()
        ]
        return "region " + ", ".join(parts)
    return "all"


def _operation_text(edit: Edit) -> str:
    if edit.scale is not None:
        return f"scale: {edit.scale:g} (rounding: {edit.rounding})"
    if edit.add_raw is not None:
        return f"add_raw: {edit.add_raw}"
    return f"set_raw: {edit.set_raw}"


def edit_rows(provenance: Mapping[str, Any], spec: EditSpec | None) -> list[dict[str, Any]]:
    """The edit list in the report's shape: one row per spec edit (selector and
    operation as written, cells changed and left alone, from E08.1's records),
    or, for an edited image (no selector exists), one row per table it changed."""
    if provenance["route"] == "edit_spec":
        assert spec is not None
        return [
            {
                "table": e["table"],
                "slot": e["slot"],
                "selector": _selector_text(spec.edits[e["index"]]),
                "operation": _operation_text(spec.edits[e["index"]]),
                "changed": len(e["changed"]),
                "unchanged": len(e["unchanged"]),
            }
            for e in provenance["spec_edits"]
        ]
    counts: dict[tuple[str, int | None], int] = {}
    for cell in provenance["cells"]:
        key = (cell["table"], cell["slot"])
        counts[key] = counts.get(key, 0) + 1
    rows = [
        {
            "table": table,
            "slot": slot,
            "selector": None,
            "operation": None,
            "changed": n,
            "unchanged": 0,
        }
        for (table, slot), n in sorted(counts.items(), key=lambda kv: (kv[0][0], kv[0][1] or 0))
    ]
    # Changed bytes outside any table (the checksum words, unmapped bytes): the
    # image changed there too, whatever the cell list says.
    tables = {t for t, _ in counts}
    for r in provenance["ranges"]:
        named = {w.split(" (")[0] for w in r["what"]}
        if r["byte_class"] in ("checksum", "unknown") or not named & tables:
            rows.append(
                {
                    "table": f"{r['byte_class']} bytes 0x{r['start']:X}-0x{r['end']:X}",
                    "slot": None,
                    "selector": None,
                    "operation": None,
                    "changed": int(r["changed"]),
                    "unchanged": 0,
                }
            )
    return rows


def _run_bounds(args: argparse.Namespace) -> None:
    """Refuse (``argument_invalid``) a seed the generator cannot take and a
    trim outside the J1979 decode the trims are stated in, the bounds the ROM
    Editor's request has (``rom_editor.STFT_LIMIT``/``LTFT_LIMIT``)."""
    if args.seed < 0:
        raise CliRefusalError(
            "argument_invalid",
            f"--seed must be >= 0 (numpy's PCG64 takes no negative seed), not {args.seed}",
        )
    for flag, value, limit in (
        ("--stft-pct", args.stft_pct, STFT_LIMIT),
        ("--ltft-pct", args.ltft_pct, LTFT_LIMIT),
    ):
        if not limit.min <= value <= limit.max:
            raise CliRefusalError(
                "argument_invalid",
                f"{flag} must be within [{limit.min:g}, {limit.max:g}] {limit.unit} "
                f"({limit.reason}), not {value:g}",
            )


def cmd_sweep(args: argparse.Namespace) -> dict[str, Any]:
    """Which timing and fuel steps would make more torque, over the cells the
    running tune's drives reached (:mod:`src.analysis.tune_sweep`)."""
    _need(
        args, "revision", "sessions", "rpm_edges", "load_edges", "timing_steps", "phi_steps_pct",
        "settle_s", "lambda_delay_s", "min_reads", "draws", "seed", "out",
    )  # fmt: skip
    data = _data(args)
    profile = _profile(args)
    out = _out_dir(args.out, _all_rom_dirs(args))
    sim = SimWorld.load(profile, plant_version=args.plant_version, rom_dirs=_rom_dirs(args))
    base = sim.load_base(BaseRef(revision=args.revision), spec_dir=Path.cwd())
    table = resolve_image(
        sim.kit, base.image, image_sha256=base.image_sha256, slot=sim.slot, rom_levers=True
    ).table
    if table is None or table.load_point_scaler is None:
        raise CliRefusalError("load_point_scaler_unresolved", "the tune's load axis was not read")
    scaler = int(table.load_point_scaler)

    def points(names: Sequence[str]) -> pd.DataFrame:
        frames: list[pd.DataFrame] = [
            read_points(
                _session_path(name, data),
                load_point_scaler=scaler,
                lambda_delay_s=args.lambda_delay_s,
                settle_s=args.settle_s,
            )
            for name in names
        ]
        joined: pd.DataFrame = pd.concat(frames, ignore_index=True)
        return joined

    mine = points(args.sessions)
    others = [n for n in args.delivery_sessions or [] if n not in args.sessions]
    delivery = pd.concat([mine, points(others)], ignore_index=True) if others else mine
    plant, plant_sha = load_torque_plant(profile)
    result = sweep(
        mine,
        delivery,
        plant,
        SweepSettings(
            timing_steps_deg=tuple(args.timing_steps),
            phi_steps_pct=tuple(args.phi_steps_pct),
            draws=args.draws,
            seed=args.seed,
            min_reads=args.min_reads,
        ),
        rpm_edges=args.rpm_edges,
        load_edges=args.load_edges,
        provenance={
            "revision": args.revision,
            "image_sha256": base.image_sha256,
            "plant_sha256": plant_sha,
            "sessions": list(args.sessions),
            "delivery_sessions": others,
            "settle_s": args.settle_s,
            "lambda_delay_s": args.lambda_delay_s,
        },
    )
    payload = {"command": "sweep", **result.to_dict()}
    out.mkdir(parents=True, exist_ok=True)
    (out / "sweep.json").write_text(_json(payload))
    return {
        "command": "sweep",
        "written": str(out / "sweep.json"),
        "caveats": list(result.caveats),
        "cells": [_sweep_row(c) for c in result.cells],
        "thin": [{"rpm": r, "load": x, "reads": n} for r, x, n in result.thin],
    }


def _sweep_row(cell: CellSweep) -> dict[str, Any]:
    """One cell's line: where the tune is, and the step each reading picks."""

    def pick(i: int) -> dict[str, Any]:
        s = cell.settings[i]
        return {
            "timing_step_deg": s.timing_step_deg,
            "phi_step_pct": s.phi_step_pct,
            "gain_pct": [round(v, 2) for v in (s.gain_p05, s.gain_p50, s.gain_p95)],
            "better_share": round(s.better_share, 3),
            "lambda": [round(v, 3) for v in (s.lambda_p05, s.lambda_p50, s.lambda_p95)],
            "timing_driven": s.timing_driven,
            "lambda_driven": s.lambda_driven,
        }

    return {
        "rpm": cell.rpm,
        "load": cell.load,
        "reads": cell.reads,
        "now": {"spark_deg": round(cell.spark_deg, 2), "phi": round(cell.phi, 3)},
        "worst_knock_deg": cell.worst_knock_deg,
        "warmest_intake_c": cell.warmest_intake_c,
        "best_by_median": pick(cell.best_by_median),
        "best_by_p05": pick(cell.best_by_p05),
        "drivers": {k: round(v, 2) for k, v in list(cell.drivers.items())[:2]},
    }


def _candidate_events(args: argparse.Namespace) -> tuple[str, ...]:
    _need(args, "candidate_events")
    events = list(args.candidate_events)
    if "none" in events:
        if events != ["none"]:
            raise CliRefusalError(
                "candidate_events_ambiguous", "none is the whole answer; do not list events with it"
            )
        return ()
    return tuple(events)


def _learned(args: argparse.Namespace) -> LearnedState:
    """The trims the caller states; the rest held (``rom_editor.LEARNED_HELD``)."""
    return learned_state(cli_learned(args.stft_pct, args.ltft_pct), origin="cli")


def _publish(out: Path, texts: Mapping[str, str], traces: pd.DataFrame) -> None:
    """Write every output to a temporary name, then move them all into place.

    A failure at any step leaves nothing of this run in ``out``: the staged
    files are removed, and so is anything already moved."""
    out.mkdir(parents=True, exist_ok=True)
    staged: dict[str, Path] = {}
    moved: list[Path] = []
    try:
        for name, text in texts.items():
            staged[name] = out / f"{name}.tmp"
            staged[name].write_text(text)
        staged[TRACES_PARQUET] = out / f"{TRACES_PARQUET}.tmp"
        traces.to_parquet(staged[TRACES_PARQUET], index=False)
        for name, tmp in staged.items():
            tmp.replace(out / name)
            moved.append(out / name)
    except BaseException:
        for leftover in [*staged.values(), *moved]:
            leftover.unlink(missing_ok=True)
        raise


def cmd_run(args: argparse.Namespace) -> dict[str, Any]:
    _need(args, "draws", "seed", "stft_pct", "ltft_pct", "design", "out")
    _run_bounds(args)
    events = _candidate_events(args)
    out = _out_dir(args.out, _all_rom_dirs(args))
    started = time.monotonic()
    world = _world(args)
    sim, base, candidate = world.sim, world.base, world.candidate
    design = load_design(args.design)
    require_base(design, base.image_sha256)
    template = sim.template(base, candidate, learned=_learned(args), candidate_events=events)
    # The pipeline the ROM Editor runs too (R25.3). The trim cells are read at
    # the design's coldest point: every point the plant accepts is warm, and a
    # design with a point in the trims' blend band shows it per cell.
    simulated = simulate_cells(
        sim.kit_for(base),
        template,
        design,
        base.image,
        candidate.image,
        sim.uncertainty,
        profile_dir=sim.profile,
        grid=args.grid,
        slot=sim.slot,
        timing_state=_timing_state(args),
        timing_coolant_c=min(p.coolant_c for p in design.points),
        all_timing_cells=True,
        draws=args.draws,
        seed=args.seed,
    )
    result, table, timing = simulated.result, simulated.cells, simulated.timing
    prov = candidate.provenance
    run_facts: dict[str, Any] = {
        "label": prov["label"],
        "seed": args.seed,
        "base": {"label": base.label, "sha256": base.image_sha256},
        "candidate": {"label": prov["label"], "sha256": candidate.image_sha256},
        "edit_route": prov["route"],
        "spec_sha256": prov["spec_sha256"],
        "edits": edit_rows(prov, world.spec),
        "design": summary(design),
        "plant_version": result.provenance["plant_version"],
        "uncertainty_sha256": result.provenance["uncertainty_sha256"],
    }
    traces = result.traces()
    document = {
        "tool": TOOL,
        "tool_version": TOOL_VERSION,
        "kind": "simulation_result",
        "label": "simulation",
        "synthetic": True,
        "versions": {
            "sim_montecarlo": MONTECARLO_TOOL_VERSION,
            "sim_cells": CELLS_TOOL_VERSION,
            "sim_report": REPORT_TOOL_VERSION,
        },
        "result_digest": result.digest(),
        "traces_session": result.session,
        "files": {"result": RESULT_JSON, "traces": TRACES_PARQUET, "report": REPORT_HTML},
        "inputs": {
            "profile": sim.profile.name,
            "base": prov["base"],
            "candidate_sha256": candidate.image_sha256,
            "design_sha256": design.sha256(),
            "design_directory_name": Path(args.design).name,
            "plant_version": result.provenance["plant_version"],
            "uncertainty_sha256": result.provenance["uncertainty_sha256"],
            "seed": args.seed,
            "draws": args.draws,
            "grid": args.grid,
            "slot": sim.slot,
            "slot_source": SLOT_SOURCE,
            "candidate_events": list(events),
            "learned": {
                "stft_pct": args.stft_pct,
                "ltft_pct": args.ltft_pct,
                "source": template.learned.source,
                "held": LEARNED_HELD,
            },
        },
        "caveats": result.caveats,
        "unresolved": result.unresolved,
        "assumptions": result.assumptions,
        "inert_parameters": result.inert_parameters,
        "coverage": result.coverage,
        "monte_carlo": result.provenance,
        "candidate": prov,
        "run": run_facts,
        "cell_table": table.to_dict(),
        "ignition_timing": timing,
        "claim": list(
            claim_line(
                sim.compare(base, candidate, in_mode=True),
                sim.kit.model,
                sim.kit.contract,
                plant_qualification(sim.kit.plant),
            )
        ),
    }
    html = render_report(table.to_json(), run=run_facts, timing=timing)
    try:
        text = _json(document) + "\n"
    except ValueError as exc:
        raise CliRefusalError(
            "result_not_finite", f"the result holds a value JSON cannot carry: {exc}"
        ) from exc
    _publish(out, {RESULT_JSON: text, REPORT_HTML: html}, traces)
    return {
        "command": "run",
        # Torque and brake power are refused for this edit by name (E07.5 item 8),
        # the same line ``inspect`` prints; the cell table's engine_torque and
        # brake_power rows are unsupported for the same reasons (E07.5a).
        "claim": document["claim"],
        "directory": str(out),
        "files": {name: str(out / name) for name in (RESULT_JSON, TRACES_PARQUET, REPORT_HTML)},
        "result_digest": document["result_digest"],
        "traces_session": document["traces_session"],
        "design_sha256": design.sha256(),
        "base_sha256": base.image_sha256,
        "candidate_sha256": candidate.image_sha256,
        "n_points": result.n_points,
        "draws": result.draws,
        "status_counts": table.status_counts,
        "weight_total": table.weight_total,
        "caveats": result.caveats,
        "ignition_timing": {
            k: timing[k]
            for k in (
                "output",
                "trims_changed",
                "other_inputs_changed",
                "summary",
                "status",
                "reasons",
            )
            if k in timing
        },
        "wall_seconds": round(time.monotonic() - started, 2),
    }


# -- command line ---------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rom_sim",
        description=(__doc__ or "").split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="subcommands:\n"
        "  design drives  pre-change drives -> a frozen, hashed point design\n"
        "  design grid    a stated rpm x load grid -> the same kind of design\n"
        "  inspect        resolved cell edits (old -> new raw, +/- %), the outputs they reach,\n"
        "                 and what blocks a number per output; runs nothing\n"
        "  run            paired Monte Carlo -> result.json, traces.parquet, report.html\n"
        "  sweep          timing and fuel steps scored by torque over driven cells\n"
        "                 -> sweep.json\n\n"
        "Run `rom_sim <subcommand> --help` (`rom_sim design drives --help`) for arguments.\n"
        "Refusals print JSON with a stable `reason` and exit 2. Output goes under --out,\n"
        "never inside the checkout.",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="subcommand")

    design = commands.add_parser(
        "design",
        help="build a frozen operating-point design (drives or grid)",
        description="Build a frozen, hashed operating-point design and write it under --out.",
    )
    kinds = design.add_subparsers(dest="kind", required=True, metavar="kind")

    drives = kinds.add_parser(
        "drives",
        help="a design from pre-change drives, all on the base revision",
        description="Warm steady reads from drives recorded on --base-revision become design "
        "points, weighted by dwell time. Writes <out>/<sha256>/design.json + design.parquet.",
    )
    _add_common(drives, sessions=True)
    drives.add_argument("--base-revision", help="the tune_revisions.yaml revision (required)")
    drives.add_argument(
        "--sessions",
        nargs="+",
        help="session names under --sessions-root, or paths with a separator (required)",
    )
    drives.add_argument(
        "--battery-v-when-unmeasured",
        type=float,
        help="volts to place a read with no module-voltage read at (required when a drive has "
        "one; recorded in the design)",
    )
    drives.add_argument("--out", type=Path, help="scratch directory, not the repo (required)")
    drives.set_defaults(handler=cmd_design_drives)

    grid = kinds.add_parser(
        "grid",
        help="a design from a stated rpm x load grid (no drives)",
        description="One point per cell centre of an rpm x load grid in Fuel Comp's axis units. "
        "Every environment value is stated; none has a default.",
    )
    _add_common(grid)
    grid.add_argument("--base-revision", help="the tune_revisions.yaml revision (required)")
    grid.add_argument("--rpm-edges", nargs="+", type=float, help="rpm cell edges (required)")
    grid.add_argument(
        "--load-edges",
        nargs="+",
        type=float,
        help="load edges, in %% (0-100), Fuel Comp's column axis unit (required)",
    )
    grid.add_argument(
        "--load-basis",
        help="how a fill-%% load becomes airflow (required): fill_fraction_as_manifold_ratio",
    )
    grid.add_argument("--baro-kpa", type=float, help="barometric pressure (required)")
    grid.add_argument("--iat-c", type=float, help="intake air temperature (required)")
    grid.add_argument("--coolant-c", type=float, help="coolant temperature (required)")
    grid.add_argument("--battery-v", type=float, help="module voltage (required)")
    grid.add_argument(
        "--rail-kpa", help="fuel rail pressure, or the word working_assumption (required)"
    )
    grid.add_argument("--throttle-pct", type=float, help="throttle position (required)")
    grid.add_argument("--pedal-flag", type=int, help="the pedal-enrichment flag byte (required)")
    grid.add_argument("--out", type=Path, help="scratch directory, not the repo (required)")
    grid.set_defaults(handler=cmd_design_grid)

    inspect = commands.add_parser(
        "inspect",
        help="what an edit changes, without running anything",
        description="Resolve the candidate and print its changed cells (old -> new raw, change "
        "in %) and the outputs compare_roms says they reach. No design, no draws, no plant.",
    )
    _add_common(inspect)
    _add_candidate(inspect)
    inspect.add_argument(
        "--regime",
        choices=list(get_args(OverrideRegime)),
        default=None,
        help="the operating regime the edit is judged in (optional). Only the closed-loop "
        "blocker (trim authority undecoded) is regime-aware: it is listed for closed_loop, "
        "and when no regime is stated since most of a drive is closed loop. Other regimes' "
        "unqualified overrides and the plant's regime_not_qualified are not consulted.",
    )
    _add_timing(inspect)
    inspect.add_argument(
        "--timing-coolant-c",
        type=float,
        help="coolant temperature the timing cells are read at (required with --high-det)",
    )
    inspect.set_defaults(handler=cmd_inspect)

    run = commands.add_parser(
        "run",
        help="a paired Monte Carlo over a design: result.json, traces.parquet, report.html",
        description="Run both ROMs over every design point and draw (common random numbers), "
        "aggregate per Fuel Comp cell, and write result.json (provenance, caveats, the cell "
        "table), traces.parquet (a _sim-* session) and report.html under --out.",
    )
    _add_common(run)
    _add_candidate(run)
    run.add_argument("--design", type=Path, help="a design directory <root>/<sha256> (required)")
    run.add_argument("--draws", type=int, help="Monte Carlo draws (required)")
    run.add_argument("--seed", type=int, help="the generator's seed, >= 0 (required)")
    run.add_argument(
        "--stft-pct",
        type=float,
        help="the learned short-term trim the base starts from, a PID 0x06 percentage "
        f"in [{STFT_LIMIT.min:g}, {STFT_LIMIT.max:g}] (required)",
    )
    run.add_argument(
        "--ltft-pct",
        type=float,
        help="the learned long-term trim the base starts from, a PID 0x07 percentage "
        f"in [{LTFT_LIMIT.min:g}, {LTFT_LIMIT.max:g}] (required)",
    )
    run.add_argument(
        "--candidate-events",
        nargs="+",
        help="what the candidate implies for the run, e.g. ecu_reflash (resets the learned "
        "trim), or `none` (required)",
    )
    run.add_argument(
        "--grid",
        choices=GRIDS,
        default="fuel_comp",
        help="the cell grid: Fuel Comp's own axes (default) or Target AFR's",
    )
    _add_timing(run)
    run.add_argument("--out", type=Path, help="scratch directory, not the repo (required)")
    run.set_defaults(handler=cmd_run)

    sweeper = commands.add_parser(
        "sweep",
        help="Monte Carlo sweep of timing and fuel steps over driven cells",
        description="Score every timing and fuel step in each rpm x load cell the running "
        "tune's drives reached, by indicated torque at the same air. MBT and the spark and "
        "lambda curves are drawn from their declared ranges. Knock is not modelled.",
    )
    _add_common(sweeper, sessions=True)
    sweeper.add_argument("--revision", help="the running tune_revisions.yaml revision (required)")
    sweeper.add_argument(
        "--sessions", nargs="+", help="drives on that tune: the starting point (required)"
    )
    sweeper.add_argument(
        "--delivery-sessions",
        nargs="+",
        help="more drives on the same engine to draw fuel delivery from (optional)",
    )
    sweeper.add_argument("--rpm-edges", nargs="+", type=float, help="rpm cell edges (required)")
    sweeper.add_argument(
        "--load-edges", nargs="+", type=float, help="load edges, the tables' X (required)"
    )
    sweeper.add_argument(
        "--timing-steps", nargs="+", type=float, help="degrees added to the timing (required)"
    )
    sweeper.add_argument(
        "--phi-steps-pct",
        nargs="+",
        type=float,
        help="percent added to the asked fuel, negative is leaner (required)",
    )
    sweeper.add_argument(
        "--settle-s", type=float, help="seconds into a rich stretch before a read counts (required)"
    )
    sweeper.add_argument(
        "--lambda-delay-s", type=float, help="how late lambda reports the mixture (required)"
    )
    sweeper.add_argument("--min-reads", type=int, help="fewest reads in a swept cell (required)")
    sweeper.add_argument("--draws", type=int, help="Monte Carlo draws (required)")
    sweeper.add_argument("--seed", type=int, help="the generator's seed, >= 0 (required)")
    sweeper.add_argument("--out", type=Path, help="scratch directory, not the repo (required)")
    sweeper.set_defaults(handler=cmd_sweep)
    return parser


def _finite(args: argparse.Namespace) -> None:
    """Refuse a non-finite number (``nan``, ``inf``) in any numeric argument:
    argparse's ``float`` accepts them and they would reach a result file."""
    for name, value in sorted(vars(args).items()):
        values = value if isinstance(value, list) else [value]
        bad = [v for v in values if isinstance(v, float) and not math.isfinite(v)]
        if bad:
            raise CliRefusalError(
                "argument_invalid",
                f"--{name.replace('_', '-')} must be finite numbers, not {bad}",
            )


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        _finite(args)
        payload = args.handler(args)
    except _REFUSALS as exc:
        reason = str(getattr(exc, "reason", type(exc).__name__))
        print(_json({"refused": reason, "message": str(getattr(exc, "message", exc))}))
        return 2
    except ValidationError as exc:
        print(_json({"refused": "invalid_input", "message": str(exc)}))
        return 2
    print(_json(payload))
    return 0


__all__ = ["edit_rows", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
