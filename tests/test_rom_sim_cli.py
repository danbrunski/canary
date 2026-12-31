"""E08.5: the ``tools/rom_sim.py`` command line, on a synthetic image pair.

The world is built once: E07.6's synthetic base image
(``tests.test_sim_montecarlo.build_kit_and_image``), written as a plain file
beside a *copy* of the Xterra profile in ``tmp_path`` whose application model
is re-pinned to that image's program spans and whose ``tune_revisions.yaml``
gains a ``SYNTH-base`` revision carrying the image's sha256. That is what lets
the CLI, which loads everything from ``--profile``, run on bytes that are not
the real program. Nothing real is committed or read, and the real profile is
never written.

Coupling created here: ``tests.test_sim_montecarlo.build_kit_and_image`` (the
image), ``tests.test_paired_scenarios`` (through it), and the shape of two
profile files (``ecu_application_model.yaml``'s ``program.identity.sha256`` and
``tune_revisions.yaml``'s ``revisions`` list), which this file edits as data.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import yaml
from pydantic import ValidationError

from src.analysis import paired_scenarios, rom_editor
from src.analysis.fuel_plant import plant_qualification
from src.analysis.rom_effects import CellEdit, RomEffectRefusalError, compare_roms, make_candidate
from src.analysis.rom_image import revision_match
from src.analysis.rom_levers import classify_edit
from src.analysis.sim_cells import CLAIM_OUTPUTS, CellTable
from src.analysis.sim_design import load_design
from src.analysis.sim_montecarlo import load_sim_kit
from src.analysis.sim_report import render_report
from src.paths import REPO_ROOT
from src.session import is_synthetic_session
from src.vehicle.tune_revisions import load_tune_revisions
from src.yaml_load import load_yaml
from tests.rom_fixtures import PROFILE, encrypted_backup_lookalike, load_byte_image
from tests.sim_builders import (
    CLI_BASE,
    CLI_LEARNED,
    GRID_ARGS,
    cli_profile_args,
    cli_run_args,
    with_maf_curve,
    write_fitted_through,
)
from tests.sim_builders import grid_design as grid_design  # noqa: F401 - fixture
from tests.sim_builders import spec_run as spec_run  # noqa: F401 - fixture
from tests.sim_builders import world as world  # noqa: F401 - fixture
from tests.twin_builders import MAF_CURVE
from tools import rom_sim

#: The tests that run against the committed Xterra slice name that vehicle; the
#: tool has no default slug (R30.4).
REAL_PROFILE = ["--profile", "nissan-xterra-2008"]
FIXTURE_SLICE = (
    REPO_ROOT / "tests" / "fixtures" / "fuel_plant" / "_capture-tuning-2026-09-23T142926"
)


#: A stated timing state (E09.7): HI DET clear, knock control active, warm.
TIMING_ARGS = ("--high-det", "clear", "--knock-control", "active", "--timing-coolant-c", "90")


def _cli(capsys: pytest.CaptureFixture[str], *argv: str | Path) -> tuple[int, dict[str, Any], str]:
    """Run ``main`` and return its exit code, stdout parsed as JSON, and stderr."""
    code = rom_sim.main([str(a) for a in argv])
    out, err = capsys.readouterr()
    return code, json.loads(out), err


# -- the end-to-end run ---------------------------------------------------------------------


def test_a_synthetic_pair_and_a_grid_design_write_all_three_files(
    world: dict[str, Any], grid_design: Path, spec_run: dict[str, Any]
) -> None:
    out, result = spec_run["out"], spec_run["result"]
    assert sorted(p.name for p in out.iterdir()) == ["report.html", "result.json", "traces.parquet"]
    # result.json: provenance, caveats and a cell table that validates.
    assert result["tool"] == "rom_sim" and result["synthetic"] is True
    table = CellTable.model_validate(result["cell_table"])
    assert table.design_sha256 == grid_design.name == result["inputs"]["design_sha256"]
    assert table.base_image_sha256 == world["sha"]
    assert table.candidate_image_sha256 == world["candidate_sha"]
    assert "structural_error_not_sampled" in result["caveats"]
    assert "parameter_uncertainty_only" in result["caveats"]
    assert result["monte_carlo"]["seed"] == 7 and result["monte_carlo"]["draws"] == 6
    assert (
        result["inputs"]["candidate_events"] == []
        and result["inputs"]["learned"]["ltft_pct"] == 2.34
    )
    assert result["candidate"]["route"] == "edit_spec"
    assert (
        result["candidate"]["cells"][0]["old"] == 128
        and result["candidate"]["cells"][0]["new"] == 148
    )
    # The edited cell is on the grid, and the change reaches BFS in a visited cell.
    assert [(c["row"], c["col"]) for c in table.overlay.model_dump()["edited_cells"]] == [(4, 4)]
    # The grid's first centre is rpm 2000 at fill byte 63..64, the edited cell: it
    # alone moves BFS (a worked +20 on 128), the eight others read other cells.
    bfs = {(c.row, c.col): c.outputs["base_fuel_schedule"] for c in table.cells if c.n_points}
    assert len(bfs) == 9 and table.n_points == 9
    assert {k for k, v in bfs.items() if v.status == "changed"} == {(4, 4)}
    assert {v.status for k, v in bfs.items() if k != (4, 4)} == {"unchanged"}
    quantiles = bfs[(4, 4)].quantiles
    assert quantiles is not None and quantiles.relative_delta is not None
    assert quantiles.relative_delta.p05 > 0.05
    # traces.parquet: a long frame under one synthetic session.
    traces = pd.read_parquet(out / "traces.parquet")
    assert set(traces["session"]) == {result["traces_session"]}
    assert is_synthetic_session(result["traces_session"])
    # One trace per simulated output; the claim rows hold no data to trace (E07.5a).
    simulated = [name for name in table.outputs if name not in CLAIM_OUTPUTS]
    assert len(traces) == table.n_points * table.draws * len(simulated)
    assert set(traces["output"]) == set(simulated)
    assert all(
        cell.outputs[name].status in ("unsupported", "no_points")
        for cell in table.cells
        for name in CLAIM_OUTPUTS
    )
    # report.html: the caveat block precedes the first chart, and the page
    # is the report of exactly this result.
    html = (out / "report.html").read_text()
    assert html.index("structural_error_not_sampled") < html.index("<svg")
    assert html.index("parameter_uncertainty_only") < html.index("<svg")
    assert html == render_report(
        json.dumps(result["cell_table"]), run=result["run"], timing=result["ignition_timing"]
    )
    for needle in (world["sha"], world["candidate_sha"], "cli test spec.yaml"):
        assert needle in html
    assert "http://" not in html and "https://" not in html


def test_the_run_prints_the_claim_line_inspect_prints(
    world: dict[str, Any], spec_run: dict[str, Any]
) -> None:
    """E07.5a: torque and power are refused for the edit by name, in the run's
    own output and in the result file, as ``inspect`` says it."""
    [line] = spec_run["result"]["claim"]
    assert line.startswith("torque/power claim for this edit (")
    assert "refused" in line
    assert line in _expected_messages(world, (world["root"] / "candidate.bin").read_bytes())


def test_the_run_facts_the_report_needs_come_from_the_provenance(spec_run: dict[str, Any]) -> None:
    run = spec_run["result"]["run"]
    assert run["seed"] == 7 and run["edit_route"] == "edit_spec"
    # The simulator's declared plant (sim_kit.yaml, E08.11), and its own
    # uncertainty declaration, not fuel-mv-1's.
    assert run["plant_version"] == "fuel-mv-2"
    mv2 = hashlib.sha256((PROFILE / "sim_uncertainty_mv2.yaml").read_bytes()).hexdigest()
    assert run["uncertainty_sha256"] == mv2
    assert run["base"]["label"] == "base.bin" and run["candidate"]["label"] == "cli test spec.yaml"
    assert run["spec_sha256"] == spec_run["result"]["candidate"]["spec_sha256"]
    assert run["edits"] == [
        {
            "table": "fuel_compensation",
            "slot": 1,
            "selector": "cells [[4, 4]]",
            "operation": "set_raw: 148",
            "changed": 1,
            "unchanged": 0,
        }
    ]
    assert run["design"]["kind"] == "grid" and run["design"]["points"] > 0
    assert run["uncertainty_sha256"] == spec_run["result"]["monte_carlo"]["uncertainty_sha256"]


def test_the_rom_file_route_makes_the_same_cell_table_as_the_spec_route(
    world: dict[str, Any],
    grid_design: Path,
    spec_run: dict[str, Any],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, payload, _ = _cli(
        capsys,
        *cli_run_args(
            world, grid_design, tmp_path, "--candidate-rom", str(world["root"] / "candidate.bin")
        ),
    )
    assert code == 0 and payload["candidate_sha256"] == world["candidate_sha"]
    via_file = json.loads((tmp_path / "result.json").read_text())
    # The claim line is printed, and saved, and is the one inspect prints (E07.5a).
    assert payload["claim"] == via_file["claim"] == spec_run["result"]["claim"]
    assert payload["claim"][0].startswith("torque/power claim for this edit (")
    assert via_file["candidate"]["route"] == "candidate_file"
    assert via_file["cell_table"] == spec_run["result"]["cell_table"]
    # The file route has no selector: one row per table the file changed.
    assert via_file["run"]["edits"] == [
        {
            "table": "fuel_compensation",
            "slot": 1,
            "selector": None,
            "operation": None,
            "changed": 1,
            "unchanged": 0,
        }
    ]
    assert (tmp_path / "report.html").read_text().count("<svg") > 0


def test_the_same_seed_writes_byte_identical_results_and_another_seed_does_not(
    world: dict[str, Any],
    grid_design: Path,
    spec_run: dict[str, Any],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    again = tmp_path / "again"
    assert (
        _cli(capsys, *cli_run_args(world, grid_design, again, "--edits", str(world["spec"])))[0]
        == 0
    )
    assert (again / "result.json").read_bytes() == (spec_run["out"] / "result.json").read_bytes()
    assert (again / "report.html").read_bytes() == (spec_run["out"] / "report.html").read_bytes()
    other = tmp_path / "other"
    args = cli_run_args(world, grid_design, other, "--edits", str(world["spec"]))
    args[args.index("--seed") + 1] = "8"
    assert _cli(capsys, *args)[0] == 0
    assert (other / "result.json").read_bytes() != (spec_run["out"] / "result.json").read_bytes()


def _editor_request(**over: Any) -> rom_editor.SimRequest:
    """The CLI run's edit, grid, environment, learned state and draws, as the
    ROM Editor's request (GRID_ARGS, LEARNED, ``world["spec"]``, _run_args)."""
    body: dict[str, Any] = dict(
        label="cli test spec.yaml",
        edits=[{"table": "fuel_compensation", "slot": 1, "cells": [[4, 4]], "set_raw": 148}],
        grid="fuel_comp",
        rpm_edges=[1900.0, 2100.0, 2900.0, 3100.0],
        load_edges=[25.0, 32.0, 60.0, 70.0],
        load_basis="fill_fraction_as_manifold_ratio",
        baro_kpa=80.0,
        iat_c=25.0,
        coolant_c=88.0,
        battery_v=14.0,
        rail_kpa="working_assumption",
        throttle_pct=20.0,
        pedal_flag=0,
        stft_pct=0.0,
        ltft_pct=2.34,
        throttle_closed_learned=0.0,
        idle_air_learned=0.0,
        evap_purge_area=0.0,
        high_det="clear",
        knock_control="active",
        candidate_events="none",
        draws=6,
        seed=7,
    )
    body.update(over)
    return rom_editor.SimRequest.model_validate(body)


def test_one_edit_through_the_rom_editor_and_the_cli_gives_the_same_cells(
    world: dict[str, Any], spec_run: dict[str, Any]
) -> None:
    """R25.3: the dashboard's simulate and ``rom_sim run`` drive one pipeline
    (``rom_editor.simulate_cells``). The same edit, grid, learned state, draws
    and seed give the same cell table and the same Monte Carlo provenance,
    whatever document each caller wraps them in (``cells`` vs ``cell_table``)."""
    registry = load_tune_revisions(world["profile"] / "tune_revisions.yaml")
    match = revision_match(world["sha"], registry)
    assert match["status"] == "matched" and match["revision"] == CLI_BASE
    editor = rom_editor.simulate_edits(world["image"], match, _editor_request(), world["profile"])
    cli = spec_run["result"]
    # The CLI's design came from ``design grid`` with GRID_ARGS, the editor's
    # from its request: one design, one candidate.
    assert editor["design"]["sha256"] == cli["inputs"]["design_sha256"]
    assert editor["candidate"]["candidate_sha256"] == world["candidate_sha"]
    assert editor["cells"] == cli["cell_table"]
    assert editor["provenance"] == cli["monte_carlo"]
    # Not vacuous: the edited cell moves, and another seed moves the quantiles.
    bfs = {
        (c["row"], c["col"]): c["outputs"]["base_fuel_schedule"]["status"]
        for c in editor["cells"]["cells"]
        if c["n_points"]
    }
    assert bfs[(4, 4)] == "changed"
    reseeded = rom_editor.simulate_edits(
        world["image"], match, _editor_request(seed=8), world["profile"]
    )
    assert reseeded["cells"] != cli["cell_table"]


#: The Map 2-5 copies of the tables the twin reads (data/<profile>/rom_map.yaml).
SLOT_2_5_TABLES = (
    "fuel_targets_maps_2_5",
    "timing_trim_a_maps_2_5",
    "timing_trim_b_maps_2_5",
    "fuel_compensation_maps_2_5",
)
#: K x1.05 in Map 2: k_constant has a copy in every slot (rom_map ``slot_offset``).
K_SLOT_2 = {"table": "k_constant", "slot": 2, "all": True, "scale": 1.05, "rounding": "nearest"}


@pytest.fixture(scope="module")
def slot_2(world: dict[str, Any], tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The CLI test's profile declaring ``map_slot: 2``, and a K edit to Map 2."""
    profile = tmp_path_factory.mktemp("slot_2") / "profile"
    shutil.copytree(world["profile"], profile)
    declaration = profile / "fuel_comp_fit.yaml"
    text = declaration.read_text()
    assert text.count("  map_slot: 1\n") == 1
    declaration.write_text(text.replace("  map_slot: 1\n", "  map_slot: 2\n"))
    # The twin refuses an inferred table (``table_unverified``), and the Map 2-5
    # copies are inferred on the real map. This synthetic vehicle states them
    # verified so Map 2 runs end to end; the real profile is untouched.
    rom_map = profile / "rom_map.yaml"
    map_text = rom_map.read_text()
    for table in SLOT_2_5_TABLES:
        start = map_text.index(f"  - id: {table}\n")
        at = map_text.index("    confidence: inferred\n", start)
        assert at < map_text.find("\n  - id: ", start + 1)
        map_text = (
            map_text[:at]
            + "    confidence: verified\n"
            + map_text[at + len("    confidence: inferred\n") :]
        )
    rom_map.write_text(map_text)
    spec = world["root"] / "k_slot_2.yaml"
    spec.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "base": {"file": "base.bin", "sha256": world["sha"]},
                "label": "cli test k_slot_2.yaml",
                "edits": [K_SLOT_2],
            }
        )
    )
    return {"profile": profile, "spec": spec}


def test_a_declared_map_slot_2_is_the_slot_both_drivers_run(
    world: dict[str, Any],
    grid_design: Path,
    slot_2: dict[str, Any],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R25.3 follow-up: the editor once simulated the constant ``SIM_SLOT = 1``
    while the CLI ran the declared ``map_slot``. On a vehicle declaring Map 2
    both run Map 2 and give the same cells, and the editor refuses a Map 1 edit
    rather than simulating a slot the CLI would not."""
    profile = slot_2["profile"]
    assert rom_editor.declared_slot(profile) == rom_editor.editor_slot(profile) == 2
    args = cli_run_args(world, grid_design, tmp_path, "--edits", str(slot_2["spec"]))
    args[args.index("--profile") + 1] = profile.name
    args[args.index("--data-dir") + 1] = str(profile.parent)
    code, payload, _ = _cli(capsys, *args)
    assert code == 0, payload
    cli = json.loads((tmp_path / "result.json").read_text())
    assert cli["inputs"]["slot"] == 2 and cli["cell_table"]["slot"] == 2
    registry = load_tune_revisions(profile / "tune_revisions.yaml")
    match = revision_match(world["sha"], registry)
    editor = rom_editor.simulate_edits(
        world["image"],
        match,
        _editor_request(label="cli test k_slot_2.yaml", edits=[K_SLOT_2]),
        profile,
    )
    assert editor["cells"] == cli["cell_table"]
    assert editor["provenance"] == cli["monte_carlo"]
    # The Map 2 K edit reaches BFS somewhere: the run is not vacuous.
    assert any(
        c["outputs"]["base_fuel_schedule"]["status"] == "changed"
        for c in editor["cells"]["cells"]
        if c["n_points"]
    )
    # A Map 1 edit is refused by the editor on this vehicle, naming Map 2.
    with pytest.raises(ValueError, match=r"simulator runs slot 2") as refused:
        rom_editor.simulate_edits(world["image"], match, _editor_request(), profile)
    assert getattr(refused.value, "reason", None) == "slot_not_simulated"


def test_simulate_cells_refuses_a_slot_the_profile_does_not_declare(
    world: dict[str, Any], grid_design: Path, slot_2: dict[str, Any]
) -> None:
    """The shared pipeline is where the drivers cannot split: handed Map 1 on a
    vehicle declaring Map 2 (as the run slot, or in the template), it refuses
    before any draw and names both slots."""
    profile = slot_2["profile"]
    loaded = load_sim_kit(profile)
    design = load_design(grid_design)

    def run(*, slot: int, template_slot: int) -> None:
        template = rom_editor.scenario_template(
            loaded.kit,
            world["sha"],
            world["candidate_sha"],
            slot=template_slot,
            learned=rom_sim._learned(argparse.Namespace(stft_pct=0.0, ltft_pct=0.0)),
            candidate_events=(),
        )
        rom_editor.simulate_cells(
            loaded.kit,
            template,
            design,
            world["image"],
            (world["root"] / "candidate.bin").read_bytes(),
            loaded.uncertainty,
            profile_dir=profile,
            grid="fuel_comp",
            slot=slot,
            timing_state=None,
            timing_coolant_c=88.0,
            all_timing_cells=False,
            draws=1,
            seed=0,
        )

    for slot, template_slot, said in (
        (1, 2, "the run slot is 1, but profile/fuel_comp_fit.yaml declares map_slot 2"),
        (2, 1, "the base ROM's slot is 1, but profile/fuel_comp_fit.yaml declares map_slot 2"),
    ):
        with pytest.raises(ValueError, match=said) as refused:
            run(slot=slot, template_slot=template_slot)
        assert getattr(refused.value, "reason", None) == "slot_not_simulated"


def test_a_run_refuses_a_negative_seed_and_a_trim_outside_the_pid_decode(
    world: dict[str, Any], grid_design: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--seed -1`` reached numpy's PCG64 and crashed (exit 1); ``--ltft-pct
    400`` ran. Both are refused at the argument boundary, before any work,
    with the bounds the ROM Editor's request has."""
    for flag, value, said in (
        ("--seed", "-1", "--seed must be >= 0"),
        ("--ltft-pct", "400", "--ltft-pct must be within [-100, 100] %"),
        ("--stft-pct", "-100.5", "--stft-pct must be within [-100, 100] %"),
    ):
        args = cli_run_args(world, grid_design, tmp_path / "out", "--edits", str(world["spec"]))
        args[args.index(flag) + 1] = value
        code, payload, _ = _cli(capsys, *args)
        assert code == 2 and payload["refused"] == "argument_invalid", payload
        assert said in payload["message"]
        assert not (tmp_path / "out").exists()
    # The bounds themselves pass the boundary. A -100 % LTFT zeroes the fuel
    # multiplier, so delivered lambda is NaN on both sides: that run completes
    # (it was refused fast_path_diverged by a NaN != NaN comparison).
    rom_sim._run_bounds(argparse.Namespace(seed=0, stft_pct=-100.0, ltft_pct=100.0))
    args = cli_run_args(world, grid_design, tmp_path / "edge", "--edits", str(world["spec"]))
    args[args.index("--seed") + 1] = "0"
    args[args.index("--ltft-pct") + 1] = "-100"
    code, payload, _ = _cli(capsys, *args)
    assert code == 0, payload
    edge = json.loads((tmp_path / "edge" / "result.json").read_text())
    assert edge["inputs"]["learned"]["ltft_pct"] == -100.0
    # Completing is not the claim: the stated trim zeroes the fuel, so delivered
    # lambda is not a number in any cell the run visited. Each says so
    # (``unsupported``, every share with a reason), never a "supported" NaN that a later
    # short-pulse decode could turn it into.
    visited = [c for c in edge["cell_table"]["cells"] if c["n_points"]]
    assert visited
    for cell in visited:
        lam = cell["outputs"]["delivered_lambda"]
        assert lam["status"] == "unsupported", (cell["row"], cell["col"], lam)
        assert lam["supported_share"] == 0.0 and lam["quantiles"] is None, lam
        assert lam["support"], lam
        for support in lam["support"]:
            assert support["status"] == "unsupported", lam
            # The cause, named at the source: not the closed-loop or short-pulse
            # reason that happens to accompany it on this fixture. An open-loop
            # cell carries only the short-pulse one, which a later decode lifts.
            assert paired_scenarios.FUEL_MULTIPLIER_ZERO in support["reasons"], lam
    # The editor's request refuses the same trims (a 422 at the route).
    for field, trim in (("ltft_pct", 400.0), ("stft_pct", -100.5)):
        with pytest.raises(ValidationError, match=field):
            _editor_request(**{field: trim})


def test_a_spec_that_names_its_own_base_needs_no_base_flags(
    world: dict[str, Any], grid_design: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = cli_run_args(world, grid_design, tmp_path, "--edits", str(world["spec"]))
    i = args.index("--base")
    del args[i : i + 5]  # --base --rom X --sha256 H
    assert "--rom" not in args
    code, payload, _ = _cli(capsys, *args)
    assert code == 0 and payload["base_sha256"] == world["sha"]


# -- inspect --------------------------------------------------------------------------------


def test_inspect_lists_the_resolved_cells_and_what_they_reach_and_runs_nothing(
    world: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = sorted(p.name for p in tmp_path.iterdir())
    code, payload, _ = _cli(
        capsys, "inspect", *cli_profile_args(world), "--edits", world["spec"], "--base",
        "--rom", world["root"] / "base.bin", "--sha256", world["sha"],
    )  # fmt: skip
    assert code == 0 and payload["command"] == "inspect"
    assert payload["ran"].startswith("nothing")
    assert payload["cells_changed"] == 1
    (cell,) = payload["cells"]
    assert (cell["table"], cell["slot"], cell["row"], cell["col"]) == ("fuel_compensation", 1, 4, 4)
    assert (cell["old"], cell["new"], cell["delta_raw"]) == (128, 148, 20)
    assert cell["pct"] == 15.625  # 20 / 128, worked by hand
    assert payload["candidate_sha256"] == world["candidate_sha"]
    assert payload["edits"][0]["selected"] == 1
    # What the edit reaches: Fuel Comp feeds BFS (a reached output is changed,
    # or unevaluable where the model cannot compute it, never unchanged).
    reached = {o["output"]: o["status"] for o in payload["reached"]["outputs"]}
    assert reached["base_fuel_schedule_word"] != "unchanged"
    assert "fuel_comp_lookup" in payload["reached"]["changed_nodes"]
    assert payload["reached"]["mode"] is None
    # The same trace under the run's contract mode, as the run's rom_report has it.
    assert payload["in_run_mode"]["mode"] == "conditional_rom_comparison"
    assert {o["output"] for o in payload["in_run_mode"]["outputs"]} == set(reached)
    assert sorted(p.name for p in tmp_path.iterdir()) == before


@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        (
            {"table": "k_constant", "slot": 1, "all": True, "scale": 1.1, "rounding": "nearest"},
            "timing_input_changed:",
        ),
        (
            {"table": "fuel_compensation", "slot": 1, "cells": [[4, 4]], "add_raw": 5},
            "timing_input_changed:",
        ),
    ],
    ids=["k", "fuel_comp"],
)
def test_an_edit_that_reaches_timing_outside_the_trims_is_not_zero_on_the_trim_grid(
    world: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
    edit: dict[str, Any],
    reason: str,
) -> None:
    """E09.7: the trims' grid holds X equal, so a K or Fuel Comp edit (each
    reaches ``ignition_timing`` per ``compare_roms`` through BFS and X) is
    unevaluable there by name, never "0 changed". A base-timing table edit is
    computed instead (the next test)."""
    spec = world["root"] / "reach.yaml"
    spec.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "base": {"file": "base.bin", "sha256": world["sha"]},
                "label": "reach",
                "edits": [edit],
            }
        )
    )
    code, payload, _ = _cli(
        capsys, "inspect", *cli_profile_args(world), "--edits", spec, *TIMING_ARGS
    )
    assert code == 0, payload
    timing = payload["ignition_timing"]
    assert timing["trims_changed"] is False
    assert timing["status"] == "unevaluable"
    assert "summary" not in timing and "cells" not in timing
    assert timing["reasons"] and all(r.startswith(reason) for r in timing["reasons"])
    assert timing["other_inputs_changed"] == timing["reasons"]
    # Without a stated state the block still names the reach after the state.
    code, payload, _ = _cli(capsys, "inspect", *cli_profile_args(world), "--edits", spec)
    assert code == 0, payload
    assert payload["ignition_timing"]["reasons"] == ["timing_state_unstated", *timing["reasons"]]


def _with_listed_timing_tables(world: dict[str, Any]) -> bytes:
    """The synthetic image with the trims' axes monotonic (8 .. 128), both
    trims a flat 50 and the 0xFFFF27C6 / 0xFFFF279A tables and calibration
    bytes at the listed images' values (tests/test_timing_rate_term.py,
    tests/test_ignition_timing.py RETARD), each placed by its rom_map id."""
    from tests.sim_builders import CALS, RETARD, TABLES

    rom_map = world["kit"].rom_map
    image = bytearray(world["image"])

    def place(table_id: str, values: Any, slot: int | None = None) -> None:
        table = rom_map.table(table_id)
        start = rom_map.table_address(table, slot if table.slot_offset is not None else None)
        flat = [v for row in values for v in row] if isinstance(values[0], tuple) else values
        assert len(flat) == table.size, table_id
        image[start : start + table.size] = bytes(flat)

    place("timing_trim_rpm_axis", [8 * (i + 1) for i in range(16)])
    place("timing_trim_load_axis", [8 * (i + 1) for i in range(16)])
    for trim in ("timing_trim_a", "timing_trim_b"):
        place(trim, [50] * 256, slot=1)
    for table_id, values in {
        "base_timing_rate_map": TABLES.rate_map_9af9,
        "base_timing_charge_map": TABLES.charge_map_9b89,
        "base_timing_rate_rpm_axis": list(TABLES.rpm_axis_c890),
        "base_timing_rate_load_axis": list(TABLES.load_axis_c88c),
        "base_timing_load_curve": list(TABLES.load_curve_cd9b),
        "base_timing_coolant_curve": list(TABLES.coolant_curve_cebb),
        "base_timing_charge_curve": list(TABLES.charge_curve_ceab),
        "base_timing_rate_coolant_curve": list(TABLES.coolant_curve_d9af),
        "base_timing_rate_charge_curve": list(TABLES.charge_curve_d60f),
        "base_timing_time_gain": [CALS.cal_880d],
        "base_timing_rate_rpm_gain": [CALS.cal_880e],
        "base_timing_rate_factor_gain": [CALS.cal_8440],
        "base_timing_time_offset": [CALS.cal_8b0c],
        "base_timing_1512_gain": [0],
        "timing_retard_26d9_map": RETARD.map_9b09,
        "timing_retard_26d9_rpm_axis": list(RETARD.rpm_axis_c8fc),
        "timing_retard_26d9_coolant_axis": list(RETARD.coolant_axis_c904),
        "timing_retard_26d0_rpm_curve": list(RETARD.curve_cc1b),
        "timing_retard_26d0_bfs_curve": list(RETARD.curve_cc2b),
        "timing_retard_26d0_coolant_curve": list(RETARD.curve_cc33),
        "timing_retard_17fa_rpm_curve": list(RETARD.curve_d335),
        "timing_retard_17fa_bfs_curve": list(RETARD.curve_d33d),
    }.items():
        place(table_id, values)
    return bytes(image)


def test_a_base_timing_table_edit_is_computed_on_the_trim_grid(
    world: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """E09.7 part B: 0x9AF9 is on ``ignition_timing``'s path (node
    ``base_timing_rate_word``), so a one-cell edit (rpm/50 56, X 64: 0x3C ->
    0x50) is neither ``unknown_bytes_changed`` nor a reach refusal: the block
    computes 0xFFFF27C6 per ROM at every trim-grid node. Hand-worked in
    tests/test_ignition_timing.py
    ``test_a_one_cell_rate_map_edit_moves_the_cells_that_read_it``: 80 cells
    move (the edited cell's bilinear support), the node (rpm word 224, X 64)
    is a range -5 .. -3 across the 1B24 band, (224, 56) exactly -3."""
    image = _with_listed_timing_tables(world)
    (world["root"] / "listed_timing.bin").write_bytes(image)
    spec = world["root"] / "rate_map.yaml"
    spec.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "base": {"file": "listed_timing.bin", "sha256": hashlib.sha256(image).hexdigest()},
                "label": "rate map",
                "edits": [{"table": "base_timing_rate_map", "cells": [[1, 2]], "add_raw": 20}],
            }
        )
    )
    code, payload, _ = _cli(
        capsys, "inspect", *cli_profile_args(world), "--edits", spec, *TIMING_ARGS
    )
    assert code == 0, payload
    timing = payload["ignition_timing"]
    assert (timing["trims_changed"], timing["base_timing_tables_changed"]) == (False, True)
    assert (timing["status"], timing["other_inputs_changed"]) == ("evaluated", [])
    assert (timing["summary"]["changed"], timing["summary"]["unevaluable"]) == (80, 0)
    by = {(c["rpm_word"], c["x"]): c for c in timing["cells"]}
    assert (by[(224, 64)]["delta_min"], by[(224, 64)]["delta_max"]) == (-5, -3)
    assert (by[(224, 56)]["status"], by[(224, 56)]["delta"]) == ("delta_if_no_clamp", -3)
    reached = {o["output"]: o["status"] for o in payload["reached"]["outputs"]}
    assert reached["ignition_timing"] == "changed"
    assert reached["base_fuel_schedule_word"] == "unchanged"
    # Without a stated state the edit is refused, as a trim edit is.
    code, payload, _ = _cli(capsys, "inspect", *cli_profile_args(world), "--edits", spec)
    assert (code, payload["refused"]) == (2, "timing_state_unstated")


def test_inspect_judges_a_masked_trim_on_the_bits_the_ecm_reads(
    world: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = world["root"] / "trim.yaml"
    spec.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "base": {"file": "base.bin", "sha256": world["sha"]},
                "label": "trim",
                "edits": [{"table": "timing_trim_a", "slot": 1, "cells": [[0, 0]], "add_raw": -1}],
            }
        )
    )
    code, payload, _ = _cli(capsys, "inspect", *cli_profile_args(world), "--edits", spec)
    # A trim edit names the HI DET latch and knock control: there is no default.
    assert (code, payload["refused"]) == (2, "timing_state_unstated")
    code, payload, _ = _cli(
        capsys, "inspect", *cli_profile_args(world), "--edits", spec, *TIMING_ARGS
    )
    assert code == 0
    timing = payload["ignition_timing"]
    assert timing["trims_changed"] and timing["summary"]["cells"] == 256
    # The synthetic image's trim axes are seeded noise, so which node reads the
    # edited cell is not pinned here (the private-ROM tests pin it); every row
    # shown is a change or names why it is not one.
    assert all(c["delta"] or c["reasons"] for c in timing["cells"])
    assert timing["torque"]["status"] == "unsupported"
    (cell,) = payload["cells"]
    assert cell["mask"] == 0x7F and cell["delta_raw"] == -1
    # A timing trim reaches the ignition outputs and leaves the fuel schedule alone.
    reached = {o["output"]: o["status"] for o in payload["reached"]["outputs"]}
    assert reached["base_fuel_schedule_word"] == "unchanged"
    assert reached["ignition_trim_selected"] != "unchanged"
    old = cell["old"] & 0x7F
    assert cell["pct"] == pytest.approx(-1 / old * 100.0, abs=1e-5) if old else cell["pct"] is None


# -- inspect names the lever and what blocks a number (E09.14a) ------------------------------


def _expected_messages(world: dict[str, Any], candidate: bytes, **kwargs: Any) -> list[str]:
    """What ``rom_levers.classify_edit`` says for the same edit: the strings
    the CLI prints and the ROM Editor shows (E09.14b calls the same function)."""
    kit = world["kit"]
    # The plant the CLI runs: sim_kit.yaml's declaration, not the contract's.
    report = compare_roms(
        world["image"],
        candidate,
        kit.rom_map,
        kit.model,
        kit.model_sha256,
        base_slot=1,
        candidate_slot=1,
        slot_source="default_slot",
        contract=kit.contract,
        mode="conditional_rom_comparison",
    )
    return list(
        classify_edit(
            report,
            rom_map=kit.rom_map,
            model=kit.model,
            contract=kit.contract,
            qualification=plant_qualification(load_sim_kit(world["profile"], None).kit.plant),
            **kwargs,
        ).messages
    )


def _trim_spec(world: dict[str, Any]) -> Path:
    spec: Path = world["root"] / "trim_lever.yaml"
    spec.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "base": {"file": "base.bin", "sha256": world["sha"]},
                "label": "trim lever",
                "edits": [{"table": "timing_trim_a", "slot": 1, "cells": [[0, 0]], "add_raw": -1}],
            }
        )
    )
    return spec


def test_inspect_names_the_lever_and_the_strings_equal_the_librarys(
    world: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["--rom", world["root"] / "base.bin", "--sha256", world["sha"]]
    # A Fuel Comp edit: closed loop, trim authority undecoded.
    code, payload, _ = _cli(
        capsys, "inspect", *cli_profile_args(world), "--edits", world["spec"], *base
    )
    assert code == 0
    levers = payload["levers"]
    assert [e["lever"] for e in levers["levers"]] == ["fuel_compensation"]
    assert levers["levers"][0]["changed_cells"] == 1
    assert "closed loop: trim authority undecoded" in "\n".join(levers["messages"])
    candidate = (world["root"] / "candidate.bin").read_bytes()
    assert levers["messages"] == _expected_messages(world, candidate)
    # Additive: the keys that were there still are.
    assert {"cells", "reached", "in_run_mode", "ranges"} <= set(payload)
    # A timing trim: the torque stage, built and not validated (E07.5 stage 4).
    code, payload, _ = _cli(
        capsys,
        "inspect",
        *cli_profile_args(world),
        "--edits",
        _trim_spec(world),
        *base,
        *TIMING_ARGS,
    )
    assert code == 0
    said = "\n".join(payload["levers"]["messages"])
    assert "torque production built, not validated" in said
    assert "spark response unmeasured" in said
    trimmed = make_candidate(
        world["image"],
        world["kit"].rom_map,
        [CellEdit("timing_trim_a", 0, 0, payload["cells"][0]["new"], slot=1)],
        base_label="x",
    ).image
    assert payload["levers"]["messages"] == _expected_messages(world, trimmed)


def test_inspect_says_a_changed_byte_outside_the_map_is_not_mapped(
    world: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """0xE584 (the timing combine's subtrahend curve, F01.6) is in no table of
    ``rom_map.yaml``, so only an edited image can express it."""
    image = bytearray(world["image"])
    image[0xE584] ^= 0x01
    saved = world["root"] / "maf.bin"
    saved.write_bytes(bytes(image))
    code, payload, _ = _cli(
        capsys, "inspect", *cli_profile_args(world), "--candidate-rom", saved,
        "--rom", world["root"] / "base.bin", "--sha256", world["sha"],
    )  # fmt: skip
    assert code == 0
    messages = payload["levers"]["messages"]
    assert any("0xE584" in m and "not mapped" in m for m in messages)
    assert payload["levers"]["messages"] == _expected_messages(world, bytes(image))
    assert {o["status"] for o in payload["levers"]["outputs"]} == {"unknown"}


def test_inspect_regime_selects_whether_the_closed_loop_blocker_applies(
    world: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    candidate = (world["root"] / "candidate.bin").read_bytes()
    base = ["--rom", world["root"] / "base.bin", "--sha256", world["sha"]]
    code, payload, _ = _cli(
        capsys, "inspect", *cli_profile_args(world), "--edits", world["spec"], *base,
        "--regime", "fuel_cut",
    )  # fmt: skip
    assert code == 0 and payload["levers"]["regime"] == "fuel_cut"
    assert "closed loop" not in "\n".join(payload["levers"]["messages"])
    assert payload["levers"]["messages"] == _expected_messages(world, candidate, regime="fuel_cut")


# -- refusals -------------------------------------------------------------------------------


def _refused(capsys: pytest.CaptureFixture[str], reason: str, *argv: str | Path) -> dict[str, Any]:
    code, payload, _ = _cli(capsys, *argv)
    assert code == 2, payload
    assert payload["refused"] == reason, payload
    assert payload["message"]
    return payload


def test_a_run_refuses_every_argument_the_result_depends_on(
    world: dict[str, Any], grid_design: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    full = cli_run_args(world, grid_design, tmp_path, "--edits", str(world["spec"]))

    def without(*flags: str) -> list[str]:
        out = list(full)
        for flag in flags:
            i = out.index(flag)
            n = 2
            if flag == "--candidate-events":
                n = 2  # ``none`` is the one value of this run's list
            del out[i : i + n]
        return out

    for flags in (
        ("--draws",),
        ("--seed",),
        ("--stft-pct",),
        ("--ltft-pct",),
        ("--candidate-events",),
        ("--design",),
    ):
        payload = _refused(capsys, "argument_missing", *without(*flags))
        assert flags[0] in payload["message"]
    assert not any(tmp_path.iterdir())


def test_a_design_refuses_what_it_was_not_told(
    world: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prof = cli_profile_args(world)
    payload = _refused(
        capsys, "argument_missing", "design", "drives", *prof, "--base-revision", CLI_BASE,
        "--out", tmp_path,
    )  # fmt: skip
    assert "--sessions" in payload["message"]
    # The grid's own refusals come through by their library names.
    keep = {"--rpm-edges", "--load-edges"}
    for flag, reason in (
        ("--baro-kpa", "environment_unstated"),
        ("--iat-c", "environment_unstated"),
        ("--coolant-c", "environment_unstated"),
        ("--battery-v", "environment_unstated"),
        ("--rail-kpa", "environment_unstated"),
        ("--throttle-pct", "environment_unstated"),
        ("--pedal-flag", "environment_unstated"),
        ("--load-basis", "load_basis_unstated"),
    ):
        args = list(GRID_ARGS)
        i = args.index(flag)
        assert flag not in keep
        del args[i : i + 2]
        payload = _refused(
            capsys, reason, "design", "grid", *prof, "--base-revision", CLI_BASE, *args,
            "--out", tmp_path,
        )  # fmt: skip
        if reason == "environment_unstated":
            assert flag.removeprefix("--").replace("-", "_") in payload["message"]
    assert not any(tmp_path.iterdir())


def test_a_drive_design_refuses_by_the_librarys_names(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The committed slice ran on ZS44A-20260920, not on its predecessor.
    _refused(
        capsys, "drive_not_on_base_revision", "design", "drives", *REAL_PROFILE,
        "--base-revision", "ZS44A-k106", "--sessions", FIXTURE_SLICE,
        "--out", tmp_path,
    )  # fmt: skip
    _refused(
        capsys, "session_missing", "design", "drives", *REAL_PROFILE,
        "--base-revision", "ZS44A-20260920", "--sessions", tmp_path / "nope",
        "--out", tmp_path,
    )  # fmt: skip
    _refused(
        capsys, "base_revision_unknown", "design", "drives", *REAL_PROFILE,
        "--base-revision", "no-such-revision", "--sessions", FIXTURE_SLICE,
        "--out", tmp_path,
    )  # fmt: skip
    assert not any(tmp_path.iterdir())


def test_the_out_directory_is_refused_inside_or_around_the_checkout() -> None:
    """The real checkout: nothing is written by this test, only the check runs."""
    for bad in (
        REPO_ROOT / "data" / "x",
        REPO_ROOT,
        REPO_ROOT.parent,
        REPO_ROOT / "tools" / ".." / "data",
    ):
        with pytest.raises(RomEffectRefusalError) as refused:
            rom_sim._out_dir(bad)
        assert refused.value.reason == "inside_checkout"
    assert rom_sim._out_dir(Path("/tmp") / "elsewhere").name == "elsewhere"
    with pytest.raises(rom_sim.CliRefusalError) as missing:
        rom_sim._out_dir(None)
    assert missing.value.reason == "argument_missing"


def test_every_writing_subcommand_checks_out_before_it_does_any_work(
    world: dict[str, Any],
    grid_design: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The checkout is moved to a scratch directory, so a regression writes
    there and not into the repository."""
    fake_repo = tmp_path / "checkout"
    fake_repo.mkdir()
    monkeypatch.setattr(rom_sim, "REPO_ROOT", fake_repo)
    out = fake_repo / "scratch"
    _refused(
        capsys, "inside_checkout", *cli_run_args(world, grid_design, out, "--edits", world["spec"])
    )
    _refused(
        capsys, "inside_checkout", "design", "grid", *cli_profile_args(world),
        "--base-revision", CLI_BASE, *GRID_ARGS, "--out", out,
    )  # fmt: skip
    _refused(
        capsys, "inside_checkout", "design", "drives", *REAL_PROFILE,
        "--base-revision", "ZS44A-20260920",
        "--sessions", FIXTURE_SLICE, "--out", out,
    )  # fmt: skip
    # A parent of the checkout is refused too: the run would write around it.
    _refused(
        capsys,
        "inside_checkout",
        *cli_run_args(world, grid_design, tmp_path, "--edits", world["spec"]),
    )
    assert not out.exists() and sorted(p.name for p in fake_repo.iterdir()) == []


def test_a_run_refuses_a_design_built_on_another_image(
    world: dict[str, Any], grid_design: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = tmp_path / "designs"
    code = rom_sim.main(
        [
            "design", "grid", *REAL_PROFILE, "--base-revision", "ZS44A-20260920", *GRID_ARGS,
            "--out", str(other),
        ]
    )  # fmt: skip
    assert code == 0
    capsys.readouterr()  # the design command's own JSON
    (real_base_design,) = other.iterdir()
    payload = _refused(
        capsys, "design_revision_mismatch",
        *cli_run_args(world, real_base_design, tmp_path / "out", "--edits", world["spec"]),
    )  # fmt: skip
    assert not (tmp_path / "out").exists()
    assert "design" in payload["message"]


def test_a_run_refuses_a_missing_or_tampered_design(
    world: dict[str, Any], grid_design: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _refused(
        capsys, "design_missing",
        *cli_run_args(world, tmp_path / "nowhere", tmp_path / "o1", "--edits", world["spec"]),
    )  # fmt: skip
    copy = tmp_path / "copy" / grid_design.name
    shutil.copytree(grid_design, copy)
    record = json.loads((copy / "design.json").read_text())
    record["plant_baseline_sha256"] = "tampered"
    (copy / "design.json").write_text(json.dumps(record))
    _refused(
        capsys, "design_hash_mismatch",
        *cli_run_args(world, copy, tmp_path / "o2", "--edits", world["spec"]),
    )  # fmt: skip


def test_a_candidate_and_a_base_are_each_stated_exactly(
    world: dict[str, Any], grid_design: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "o"
    both = cli_run_args(world, grid_design, out, "--edits", world["spec"])
    both += ["--candidate-rom", str(world["root"] / "candidate.bin")]
    _refused(capsys, "candidate_unstated", *both)
    neither = cli_run_args(world, grid_design, out)
    _refused(capsys, "candidate_unstated", *neither)
    cand = ["--candidate-rom", str(world["root"] / "candidate.bin")]
    prof = cli_profile_args(world)
    _refused(capsys, "base_unstated", "inspect", *prof, *cand)
    _refused(capsys, "base_ambiguous", "inspect", *prof, *cand, "--revision", CLI_BASE,
             "--rom", world["root"] / "base.bin", "--sha256", world["sha"])  # fmt: skip
    _refused(
        capsys, "argument_missing", "inspect", *prof, *cand, "--rom", world["root"] / "base.bin"
    )
    _refused(
        capsys, "argument_missing", "inspect", *prof, *cand, "--revision", CLI_BASE, "--sha256", "a"
    )
    _refused(
        capsys, "candidate_events_ambiguous",
        *cli_run_args(world, grid_design, out, "--edits", world["spec"]), "--candidate-events",
        "none", "ecu_reflash",
    )  # fmt: skip
    assert not out.exists()


def test_the_librarys_refusals_surface_by_their_own_reasons(
    world: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prof = cli_profile_args(world)
    base = ["--rom", world["root"] / "base.bin", "--sha256", world["sha"]]
    # A base that is not the file it names.
    _refused(capsys, "image_hash_mismatch", "inspect", *prof, "--edits", world["spec"],
             "--rom", world["root"] / "base.bin", "--sha256", "1" * 64)  # fmt: skip
    # A spec on another base than the one given.
    _refused(capsys, "base_mismatch", "inspect", *prof, "--edits", world["spec_other_base"], *base)
    # An edit that changes nothing.
    _refused(capsys, "no_op_edit", "inspect", *prof, "--edits", world["spec_no_op"], *base)
    _refused(capsys, "edit_spec_not_found", "inspect", *prof, "--edits", tmp_path / "x.yaml", *base)
    # A file that is not an image the simulator can use: UpRev's encrypted backup.
    backup = tmp_path / "backup.bin"
    backup.write_bytes(encrypted_backup_lookalike())
    payload = _refused(
        capsys, "image_unreadable", "inspect", *prof, "--candidate-rom", backup, *base
    )
    assert "backup" in payload["message"].lower()
    _refused(
        capsys, "image_not_found", "inspect", *prof, "--candidate-rom", tmp_path / "gone", *base
    )
    # A revision without a ROM directory to find its image in.
    _refused(
        capsys,
        "image_not_found",
        "inspect",
        *prof,
        "--revision",
        CLI_BASE,
        "--edits",
        world["spec"],
        "--rom-dir",
        tmp_path,
    )
    # Not a profile.
    _refused(
        capsys,
        "profile_not_found",
        "inspect",
        "--profile",
        "none",
        "--data-dir",
        tmp_path,
        "--edits",
        world["spec"],
    )


def test_the_revision_route_finds_its_image_in_the_rom_dirs_or_the_environment(
    world: dict[str, Any],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prof = cli_profile_args(world)
    # The registry names a rom_file for the real revisions only; a synthetic
    # revision with an image_sha256 is found by hash among --image files, which
    # the CLI does not take, so its refusal is the resolver's own.
    monkeypatch.delenv("CANARY_ROM_DIRS", raising=False)
    _refused(
        capsys,
        "image_not_found",
        "inspect",
        *prof,
        "--revision",
        CLI_BASE,
        "--edits",
        world["spec"],
    )
    monkeypatch.setenv("CANARY_ROM_DIRS", str(tmp_path))
    _refused(
        capsys,
        "image_not_found",
        "inspect",
        *prof,
        "--revision",
        CLI_BASE,
        "--edits",
        world["spec"],
    )


@pytest.fixture(scope="module")
def recurved(world: dict[str, Any], tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """A flashed MAF curve edit as the base: the curve the plant was fitted through is only
    in the tune flashed before it, ``original.bin`` in the ROM directory."""
    root = tmp_path_factory.mktemp("recurved")
    profile, roms = root / "profile", root / "roms"
    shutil.copytree(world["profile"], profile)
    roms.mkdir()
    kit = world["kit"]
    # Any tune with the curve will do; the resolver reads only one whose load-byte tables are.
    original = with_maf_curve(load_byte_image(), kit)
    edited = with_maf_curve(world["image"], kit, [round(1.05 * v) for v in MAF_CURVE])
    write_fitted_through(profile, kit, original)
    (roms / "original.bin").write_bytes(original)
    (root / "base.bin").write_bytes(edited)
    sha = hashlib.sha256(edited).hexdigest()
    path = profile / "tune_revisions.yaml"
    registry = load_yaml(path.read_text())
    at = next(i for i, r in enumerate(registry["revisions"]) if r["revision"] == CLI_BASE)
    recorded = registry["revisions"][at]
    recorded |= {
        "image_sha256": hashlib.sha256(original).hexdigest(),
        "rom_file": "original.bin",
    }
    registry["revisions"].insert(
        at + 1,
        {
            "revision": "SYNTH-recurved",
            "calibration_id": recorded["calibration_id"],
            "flashed_at": "2026-10-09T01:00:00Z",
            "flashed_at_precision": "exact",
            "image_sha256": sha,
            "notes": "synthetic: the MAF curve 5 % up",
        },
    )
    path.write_text(yaml.safe_dump(registry, sort_keys=False))
    spec = root / "k.yaml"
    edit = {"table": "k_constant", "slot": 1, "all": True, "scale": 1.05, "rounding": "nearest"}
    spec.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "base": {"file": "base.bin", "sha256": sha},
                "label": "K on an edited MAF curve",
                "edits": [edit],
            }
        )
    )
    return {"root": root, "profile": profile, "sha": sha, "spec": spec, "roms": roms}


def test_a_run_on_an_edited_maf_curve_finds_the_plants_in_a_recorded_tune(
    recurved: dict[str, Any],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E09.8: what the base reports at a grid point takes the curve the plant was fitted
    through. With the tune that has it in ``--rom-dir`` the run is made; without it, refused,
    and the message names the flag."""
    monkeypatch.delenv("CANARY_ROM_DIRS", raising=False)
    prof = cli_profile_args(recurved)
    code, payload, _ = _cli(
        capsys,
        *("design", "grid", *prof, "--base-revision", "SYNTH-recurved", *GRID_ARGS),
        *("--out", tmp_path / "designs"),
    )
    assert code == 0, payload
    (design,) = (tmp_path / "designs").iterdir()
    edits = ("--edits", recurved["spec"])
    refused = _refused(
        capsys,
        "plant_maf_curve_not_found",
        *cli_run_args(recurved, design, tmp_path / "refused", *edits),
    )
    assert "--rom-dir" in refused["message"] and "ROM library" in refused["message"]
    out = tmp_path / "run"
    code, payload, _ = _cli(
        capsys, *cli_run_args(recurved, design, out, *edits, "--rom-dir", recurved["roms"])
    )
    assert code == 0, payload
    result = json.loads((out / "result.json").read_text())
    cells = [c for c in result["cell_table"]["cells"] if c["n_points"]]
    assert any(c["outputs"]["base_fuel_schedule"]["status"] == "changed" for c in cells)
    assert "the airflow at a grid point is the plant's" in json.dumps(result)


# -- the clean process ----------------------------------------------------------------------

_WRITE_PATHS = ("src.control", "src.daemon", "src.dashboard", "src.mcp_server", "can", "serial")
_ALLOWED_COLLECTION = {"src.collection", "src.collection.kline", "src.collection.kline.names"}


def test_the_command_line_imports_nothing_that_talks_to_the_ecu(
    world: dict[str, Any], tmp_path: Path
) -> None:
    """Every subcommand's code path, in a fresh interpreter."""
    designs = tmp_path / "designs"
    run = tmp_path / "run"
    prof = cli_profile_args(world)
    base = ["--rom", str(world["root"] / "base.bin"), "--sha256", world["sha"]]
    steps = [
        ["design", "grid", *prof, "--base-revision", CLI_BASE, *GRID_ARGS, "--out", str(designs)],
        ["inspect", *prof, "--edits", str(world["spec"]), *base],
        ["inspect", *prof, "--candidate-rom", str(world["root"] / "candidate.bin"), *base],
        # design drives, on the committed slice and the real profile.
        [
            "design", "drives", *REAL_PROFILE, "--base-revision", "ZS44A-20260920",
            "--sessions", str(FIXTURE_SLICE),
            "--battery-v-when-unmeasured", "14.0", "--out", str(tmp_path / "drive_designs"),
        ],
    ]  # fmt: skip
    # The design directory's name is its sha256, known only after step one.
    runner = textwrap.dedent(
        """
        import json, sys
        from pathlib import Path
        from tools import rom_sim
        first, rest = json.loads(sys.argv[1]), json.loads(sys.argv[2])
        for argv in first:
            assert rom_sim.main(argv) == 0, argv
        (design,) = Path(sys.argv[3]).iterdir()
        for argv in rest:
            assert rom_sim.main([a.replace("@DESIGN@", str(design)) for a in argv]) == 0, argv
        print(json.dumps(sorted(sys.modules)))
        """
    )
    rest = [
        [
            "run",
            *prof,
            *base,
            "--edits",
            str(world["spec"]),
            "--design",
            "@DESIGN@",
            "--draws",
            "2",
            "--seed",
            "1",
            *CLI_LEARNED,
            "--out",
            str(run),
        ]  # fmt: skip
    ]
    done = subprocess.run(
        [sys.executable, "-c", runner, json.dumps(steps), json.dumps(rest), str(designs)],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=600,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    loaded = json.loads(done.stdout.strip().splitlines()[-1])
    assert "tools.rom_sim" in loaded and "src.analysis.sim_report" in loaded
    reached = [
        m
        for m in loaded
        if any(m == p or m.startswith(p + ".") for p in _WRITE_PATHS)
        or (m.startswith("src.collection") and m not in _ALLOWED_COLLECTION)
    ]
    assert reached == []
    assert (run / "result.json").is_file()


# -- --help ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "mentions"),
    [
        ([], ["design drives", "design grid", "inspect", "run", "inside the checkout", "exit 2"]),
        (["design"], ["drives", "grid"]),
        (
            ["design", "drives"],
            [
                "--base-revision",
                "--sessions",
                "--sessions-root",
                "--battery-v-when-unmeasured",
                "--rom-dir",
                "--out",
                "--profile",
                "--plant-version",
            ],
        ),  # fmt: skip
        (
            ["design", "grid"],
            [
                "--rpm-edges",
                "--load-edges",
                "--load-basis",
                "--baro-kpa",
                "--iat-c",
                "--coolant-c",
                "--battery-v",
                "--rail-kpa",
                "--throttle-pct",
                "--pedal-flag",
                "--out",
            ],
        ),  # fmt: skip
        (
            ["inspect"],
            [
                "--edits",
                "--candidate-rom",
                "--revision",
                "--rom",
                "--sha256",
                "--base",
                "--rom-dir",
            ],
        ),
        (
            ["run"],
            [
                "--edits",
                "--candidate-rom",
                "--revision",
                "--design",
                "--draws",
                "--seed",
                "--stft-pct",
                "--ltft-pct",
                "--candidate-events",
                "--grid",
                "--plant-version",
                "--out",
                "result.json",
                "traces.parquet",
                "report.html",
            ],
        ),  # fmt: skip
    ],
)
def test_help_documents_every_subcommand_and_argument(
    argv: list[str], mentions: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exited:
        rom_sim.main([*argv, "--help"])
    assert exited.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    missing = [m for m in mentions if m not in text]
    assert missing == []


def test_every_option_of_every_subcommand_is_in_its_help(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Introspect the parser: an argument added without help text is a failure."""
    parser = rom_sim._parser()
    stack: list[tuple[tuple[str, ...], argparse.ArgumentParser]] = [((), parser)]
    seen = 0
    while stack:
        path, p = stack.pop()
        for action in p._actions:
            if action.option_strings and action.dest != "help":
                assert action.help, (path, action.option_strings)
                seen += 1
            sub = getattr(action, "choices", None)
            if isinstance(sub, dict):
                stack.extend(((*path, name), q) for name, q in sub.items())
    assert seen > 30


# -- review fixes: where outputs may go, non-finite numbers, partial outputs ------------------


def test_the_out_directory_is_refused_inside_or_around_a_rom_directory(
    world: dict[str, Any],
    grid_design: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "roms"
    library.mkdir()
    link = tmp_path / "link"
    link.symlink_to(library)
    monkeypatch.delenv("CANARY_ROM_DIRS", raising=False)
    # By flag: inside, the directory itself, around it, and through a symlink.
    for out in (library / "zzsim", library, tmp_path, link / "zzsim"):
        _refused(
            capsys, "inside_rom_library",
            *cli_run_args(world, grid_design, out, "--edits", world["spec"], "--rom-dir", library),
        )  # fmt: skip
        _refused(
            capsys, "inside_rom_library", "design", "grid", *cli_profile_args(world),
            "--base-revision", CLI_BASE, *GRID_ARGS, "--rom-dir", library, "--out", out,
        )  # fmt: skip
        _refused(
            capsys, "inside_rom_library", "design", "drives", "--base-revision", "ZS44A-20260920",
            "--sessions", FIXTURE_SLICE, "--rom-dir", library,
            "--out", out,
        )  # fmt: skip
    # By environment, with no flag at all.
    monkeypatch.setenv("CANARY_ROM_DIRS", str(library))
    _refused(
        capsys, "inside_rom_library",
        *cli_run_args(world, grid_design, library / "zzsim", "--edits", world["spec"]),
    )  # fmt: skip
    assert sorted(p.name for p in library.iterdir()) == []
    # A directory beside it is fine.
    monkeypatch.delenv("CANARY_ROM_DIRS")
    other = tmp_path / "elsewhere"
    code = rom_sim.main(cli_run_args(world, grid_design, other, "--edits", str(world["spec"])))
    capsys.readouterr()
    assert code == 0 and (other / "result.json").is_file()


@pytest.mark.parametrize("value", ["nan", "inf"])
@pytest.mark.parametrize("flag", ["--stft-pct", "--ltft-pct"])
def test_a_non_finite_number_is_refused_and_nothing_is_written(
    world: dict[str, Any],
    grid_design: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flag: str,
    value: str,
) -> None:
    args = cli_run_args(world, grid_design, tmp_path / "o", "--edits", world["spec"])
    args[args.index(flag) + 1] = value
    payload = _refused(capsys, "argument_invalid", *args)
    assert flag in payload["message"]
    assert not (tmp_path / "o").exists()
    # The grid's numbers and edges are checked the same way.
    grid = list(GRID_ARGS)
    grid[grid.index("--baro-kpa") + 1] = value
    _refused(
        capsys, "argument_invalid", "design", "grid", *cli_profile_args(world),
        "--base-revision", CLI_BASE, *grid, "--out", tmp_path / "d",
    )  # fmt: skip
    edges = list(GRID_ARGS)
    edges[edges.index("--rpm-edges") + 1] = value
    _refused(
        capsys, "argument_invalid", "design", "grid", *cli_profile_args(world),
        "--base-revision", CLI_BASE, *edges, "--out", tmp_path / "d",
    )  # fmt: skip
    assert not (tmp_path / "d").exists()


def test_a_failure_while_publishing_leaves_no_partial_outputs(
    world: dict[str, Any],
    grid_design: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = cli_run_args(world, grid_design, tmp_path / "o", "--edits", world["spec"])
    # The result cannot be serialised: refused, and not even the traces appear.
    real_json = rom_sim._json

    def unserialisable(payload: Any) -> str:
        if "cell_table" in payload:  # the result file, not a refusal being printed
            raise ValueError("Out of range float values are not JSON compliant")
        return real_json(payload)

    monkeypatch.setattr(rom_sim, "_json", unserialisable)
    _refused(capsys, "result_not_finite", *args)
    assert not (tmp_path / "o").exists() or not any((tmp_path / "o").iterdir())
    monkeypatch.setattr(rom_sim, "_json", real_json)
    # A move that fails after others succeeded takes the earlier ones back.
    calls: list[Path] = []
    real_replace = Path.replace

    def failing_replace(self: Path, target: Any) -> Any:
        calls.append(self)
        if len(calls) == 3:
            raise OSError("disk went away")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_replace)
    with pytest.raises(OSError, match="disk went away"):
        rom_sim.main([str(a) for a in args])
    capsys.readouterr()
    assert len(calls) == 3
    assert sorted(p.name for p in (tmp_path / "o").iterdir()) == []


def test_a_missing_required_argument_is_json_not_usage_text(
    world: dict[str, Any], grid_design: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prof = cli_profile_args(world)
    drop = {"--out", "--base-revision", "--rpm-edges", "--load-edges"}
    for flag in sorted(drop):
        args = list(GRID_ARGS) + ["--base-revision", CLI_BASE, "--out", str(tmp_path / "d")]
        i = args.index(flag)
        j = i + 1
        while j < len(args) and not args[j].startswith("--"):
            j += 1
        del args[i:j]
        payload = _refused(capsys, "argument_missing", "design", "grid", *prof, *args)
        assert flag in payload["message"]
    payload = _refused(capsys, "argument_missing", "design", "drives", *prof)
    assert "--base-revision" in payload["message"] and "--sessions" in payload["message"]
    assert "--out" in payload["message"]
    run = cli_run_args(world, grid_design, tmp_path / "o", "--edits", world["spec"])
    del run[run.index("--out") : run.index("--out") + 2]
    assert "--out" in _refused(capsys, "argument_missing", *run)["message"]
    assert not (tmp_path / "d").exists()


def test_a_file_route_lists_the_changed_bytes_outside_any_table(
    world: dict[str, Any],
    grid_design: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An image saved elsewhere also has its checksum words changed; the edit
    list says so beside the table cells."""
    image = bytearray((world["root"] / "candidate.bin").read_bytes())
    word = world["kit"].rom_map.checksums.sum_offset
    for k in range(4):
        image[word + k] ^= 0xFF
    saved = world["root"] / "candidate_checksum.bin"
    saved.write_bytes(bytes(image))
    out = tmp_path / "o"
    code, _, _ = _cli(
        capsys,
        *cli_run_args(world, grid_design, out, "--candidate-rom", str(saved)),
    )
    assert code == 0
    rows = json.loads((out / "result.json").read_text())["run"]["edits"]
    assert rows[0]["table"] == "fuel_compensation" and rows[0]["changed"] == 1
    (extra,) = rows[1:]
    assert extra["table"] == f"checksum bytes 0x{word:X}-0x{word + 3:X}"
    assert (extra["changed"], extra["slot"], extra["selector"]) == (4, None, None)
    assert extra["table"] in (out / "report.html").read_text()
