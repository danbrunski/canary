"""Any tune can be simulated, flashed or not, and so can CANary's own ROM (W13.C).

The known answers: the UpRev-format tune and the CANary ROM built from it give identical
numbers for the same edit; and an unflashed export with a further edit gives the
candidate numbers the recorded base gives with both edits.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pytest

from src.analysis import rom_editor, rom_sim_base
from src.analysis.rom_effects import classify, coverage_spans
from src.analysis.rom_image import revision_match, sha256_hex
from src.analysis.sim_contract import SimulationRefusalError
from src.analysis.sim_montecarlo import MonteCarloResult, run_monte_carlo
from src.vehicle.tune_revisions import TuneRevision, TuneRevisionRegistry
from tests.canary_pair_builders import RECIPE, UNFLASHED, Pair, made_up_pair, real_pair
from tests.sim_builders import FC_EDIT, K_EDIT

#: The outputs a base and a candidate each have a number for without the plant.
ECU_OUTPUTS = ("base_fuel_schedule", "target_phi")

FUEL_EDIT: dict[str, Any] = {
    "table": "fuel_targets",
    "slot": 1,
    "cells": [[r, c] for r in range(8) for c in range(8)],
    "add_raw": 2,
}
TRIM_EDIT: dict[str, Any] = {
    "table": "timing_trim_b",
    "slot": 1,
    "cells": [[r, c] for r in range(8, 14) for c in range(4, 12)],
    "add_raw": 1,
}
#: A table that sits at the same address in both images.
CAP_EDIT: dict[str, Any] = {"table": "first_gear_torque_cap", "all": True, "set_raw": 900}


@pytest.fixture(scope="module")
def pair(tmp_path_factory: pytest.TempPathFactory) -> Pair:
    return made_up_pair(tmp_path_factory.mktemp("data"))


@pytest.fixture(scope="module")
def real() -> Pair:
    return real_pair()


@pytest.fixture(params=["pair", pytest.param("real", marks=pytest.mark.slow)])
def either(request: pytest.FixtureRequest) -> Pair:
    found: Pair = request.getfixturevalue(request.param)
    return found


def numbers(out: dict[str, Any]) -> dict[str, Any]:
    """A result without what names the images it ran on: every hash, the edit spec and
    the two statements about the base."""

    def plain(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: plain(v) for k, v in value.items() if not re.search("sha256|digest", k)}
        return [plain(v) for v in value] if isinstance(value, list) else value

    kept = plain({k: v for k, v in out.items() if k not in ("candidate", "spec_yaml")})
    said = (rom_sim_base.SIMULATED_LAYOUT, "no flash of this tune is on record")
    kept["caveats"] = [c for c in kept["caveats"] if not c.startswith(said)]
    assert isinstance(kept, dict)
    return kept


# --- CANary's own ROM ------------------------------------------------------------------


@pytest.mark.parametrize(
    "edits",
    [[FC_EDIT], [K_EDIT], [FUEL_EDIT], [TRIM_EDIT], [CAP_EDIT], [FC_EDIT, K_EDIT, FUEL_EDIT]],
    ids=["fuel_comp", "k", "fuel_targets", "timing", "cap", "three"],
)
def test_canarys_rom_gives_the_numbers_of_the_tune_it_was_built_from(
    either: Pair, edits: list[dict[str, Any]]
) -> None:
    theirs, ours = (either.simulate(image, edits) for image in (either.tuned, either.canary))
    assert numbers(ours) == numbers(theirs)
    # Not a comparison of nothing (the cap reaches fuel only where a pedal asks for torque).
    assert ours["coverage"]["base_fuel_schedule"] > 0 or edits == [CAP_EDIT]
    # Said openly, and the caller's own image is still the one the result names.
    assert rom_sim_base.SIMULATED_LAYOUT in ours["caveats"]
    assert rom_sim_base.SIMULATED_LAYOUT not in theirs["caveats"]
    assert ours["candidate"]["base_sha256"] == sha256_hex(either.canary)
    stood_in = ours["candidate"]["simulated_as"]
    assert stood_in["base_image_sha256"] == ours["provenance"]["base_image_sha256"]
    assert stood_in["candidate_image_sha256"] == ours["provenance"]["candidate_image_sha256"]
    assert "simulated_as" not in theirs["candidate"]


def test_one_different_table_cell_shows(pair: Pair) -> None:
    """The comparison above can fail: K 0.1 % higher in CANary's ROM alone."""
    at = next(t.factory[0] for t in RECIPE.tables if t.id == "k_constant")
    other = bytearray(pair.canary)
    k = int.from_bytes(other[at : at + 2], "big")
    other[at : at + 2] = (k + 29).to_bytes(2, "big")
    theirs = pair.simulate(pair.tuned, [FC_EDIT])
    assert numbers(pair.simulate(bytes(other), [FC_EDIT])) != numbers(theirs)


def test_no_byte_the_simulator_reads_differs(either: Pair) -> None:
    """Whatever the grid above visits: the program and the calibration bytes that do differ
    (the id, the speed-cut byte, the unused factory copies) are read by no modeled node."""
    base = rom_editor.library_base(either.canary, UNFLASHED)
    modeled = rom_sim_base.modeled_base(base, either.kit, either.profile, slot=1)
    spans = coverage_spans(either.kit.model, either.rom_map, 1)
    ours = modeled.base.image
    differ = [a for a in range(len(ours)) if ours[a] != either.tuned[a]]
    assert RECIPE.calibration.edits[0].address in differ
    read = {hex(a) for a in differ if classify(a, spans)[0] in ("consumed", "regime_limit")}
    assert read == set()


def test_an_edited_table_is_read_where_the_ecm_reads_it(pair: Pair) -> None:
    """Timing trim A has two factory copies. An edit changes the first, which is the one
    the receiver loads, so that is the one simulated."""
    trim = next(t for t in RECIPE.tables if t.id == "timing_trim_a")
    edit = {**TRIM_EDIT, "table": "timing_trim_a", "slot": None}
    image = rom_editor.export_edits(pair.canary, UNFLASHED, "x", [edit], pair.profile).image
    first, second = (image[at : at + trim.size] for at in trim.factory)
    assert first != second
    base = rom_editor.library_base(image, UNFLASHED)
    modeled = rom_sim_base.modeled_base(base, pair.kit, pair.profile, slot=1)
    at = RECIPE.slot + trim.slot_offset
    assert modeled.base.image[at : at + trim.size] == first


def test_a_preview_of_canarys_rom_has_its_levers_and_its_own_addresses(either: Pair) -> None:
    edit = {**FUEL_EDIT, "slot": None}
    ours = rom_editor.preview_edits(
        either.canary, UNFLASHED, "x", [edit], either.profile, kit=either.kit
    )
    theirs = rom_editor.preview_edits(
        either.tuned, UNFLASHED, "x", [FUEL_EDIT], either.profile, kit=either.kit
    )
    assert ours["sim_base"]["ok"] and ours["sim_base"]["reason"] is None
    assert ours["levers"] == theirs["levers"] and ours["levers"]["messages"]
    assert ours["provenance"]["ranges"] == theirs["provenance"]["ranges"]
    home = next(t.factory[0] for t in RECIPE.tables if t.id == "fuel_targets")
    cells = ours["provenance"]["cells"]
    assert [c["address"] for c in cells] == [home + k for k in range(64)]
    assert ours["export"]["ok"] and sha256_hex(either.canary) in ours["spec_yaml"]
    # What the page would load or export is the caller's own image with the edit.
    exported = rom_editor.export_edits(either.canary, UNFLASHED, "x", [edit], either.profile)
    assert exported.image[home] == cells[0]["new"]
    assert ours["candidate_sha256"] not in json.dumps(ours["provenance"]["simulated_as"])


def test_a_rom_with_our_id_and_another_program_is_not_simulated(pair: Pair) -> None:
    other = bytearray(pair.canary)
    other[0x040000] ^= 1
    with pytest.raises(SimulationRefusalError) as refused:
        pair.simulate(bytes(other), [FC_EDIT])
    assert refused.value.reason == rom_editor.SIM_OTHER_PROGRAM
    edit = {**FUEL_EDIT, "slot": None}
    shown = rom_editor.preview_edits(
        bytes(other), UNFLASHED, "x", [edit], pair.profile, kit=pair.kit
    )
    assert shown["levers"] is None and not shown["sim_base"]["ok"]
    assert shown["sim_base"]["reason"] == rom_editor.SIM_OTHER_PROGRAM


# --- a tune that was never flashed -----------------------------------------------------


def flashed(image: bytes, when: datetime) -> TuneRevisionRegistry:
    return TuneRevisionRegistry(
        revisions=[TuneRevision(revision="T-1", flashed_at=when, image_sha256=sha256_hex(image))]
    )


NOW, BEFORE = datetime(2026, 12, 27, tzinfo=UTC), datetime(2026, 10, 1, tzinfo=UTC)


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[MonteCarloResult]:
    """Every paired run's own arrays, in order."""
    seen: list[MonteCarloResult] = []

    def spy(*args: Any, **kwargs: Any) -> MonteCarloResult:
        seen.append(run_monte_carlo(*args, **kwargs))
        return seen[-1]

    monkeypatch.setattr(rom_editor, "run_monte_carlo", spy)
    return seen


@pytest.mark.parametrize("canary", [False, True], ids=["uprev", "canary"])
def test_an_unflashed_export_edited_again_is_both_edits_on_the_recorded_base(
    either: Pair, runs: list[MonteCarloResult], canary: bool
) -> None:
    """Both runs hold the trims to the engine of now, so the same outputs are answered.
    In closed loop the pulse and the trim are relative to the tune the trims were learned
    on, which is the point of naming another base: those compare in open loop only."""
    base = either.canary if canary else either.tuned
    registry = flashed(base, NOW)
    match = revision_match(sha256_hex(base), registry)
    first, second = [FC_EDIT, TRIM_EDIT], [K_EDIT, FUEL_EDIT]
    if canary:
        first, second = ([{**e, "slot": None} for e in edits] for edits in (first, second))
    exported = rom_editor.export_edits(base, match, "tried in RAM", first, either.profile).image
    whole = either.simulate(base, [*first, *second], match, registry)
    again = either.simulate(exported, second)
    both, further = runs
    for name in ECU_OUTPUTS:
        assert np.isfinite(further.candidate[name]).any()
        np.testing.assert_array_equal(further.candidate[name], both.candidate[name])
        # Not a comparison of nothing: the second base is already part of the way there.
        assert not np.array_equal(further.base[name], both.base[name]) or name == "target_phi"
    opened = further.loop == "open_loop"
    assert opened.any() and np.array_equal(opened, both.loop == "open_loop")
    for name in ("injector_pulse_ms", "fuel_trim_total_pct"):
        np.testing.assert_array_equal(further.candidate[name][opened], both.candidate[name][opened])
    assert whole["design"]["base_revision"] == "T-1" and again["design"]["base_revision"] is None
    assert again["coverage"] == whole["coverage"]


def test_an_unflashed_tune_runs_on_the_engine_of_now_and_says_so(pair: Pair) -> None:
    """The plant is the old engine's. A tune flashed on that engine has a lambda; one never
    flashed can only be run on the engine in the vehicle now, which no plant describes."""
    registry = flashed(pair.tuned, BEFORE)
    match = revision_match(sha256_hex(pair.tuned), registry)
    then = pair.simulate(pair.tuned, [K_EDIT], match, registry)
    never = pair.simulate(pair.tuned, [K_EDIT])
    assert then["coverage"]["delivered_lambda"] > 0 == never["coverage"]["delivered_lambda"]
    assert "base_plant_hardware_mismatch:supercharged_2026_12" in never["unresolved"]
    assert then["coverage"]["base_fuel_schedule"] == never["coverage"]["base_fuel_schedule"]
    (said,) = set(never["caveats"]) - set(then["caveats"])
    assert said.startswith("no flash of this tune is on record: taken to run on the engine")
    unread = pair.simulate(pair.tuned, [K_EDIT], {**UNFLASHED, "reason": "history unreadable"})
    assert any(c.startswith("history unreadable: taken") for c in unread["caveats"])
    # A flash CANary recorded itself is in the merged history, not the vehicle's own file.
    kept = pair.simulate(pair.tuned, [K_EDIT], match, flashed(pair.tuned, NOW))
    assert kept["coverage"] == never["coverage"] and kept["caveats"] == then["caveats"]
