"""The torque cap as a throttle ceiling (E09.5): the ECM's own chain from a torque limit
to a target opening, and what the paired run does with it.

Synthetic images with invented, monotone tables; the operator's files, when present, give
the known answer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from itertools import pairwise
from typing import Any

import pytest

from src.analysis.fuel_plant import plant_qualification
from src.analysis.osiris import Container
from src.analysis.paired_scenarios import OUTPUTS, SimKit, run_paired
from src.analysis.rom_effects import compare_roms
from src.analysis.rom_levers import TEXT_LIMIT, classify_edit
from src.analysis.torque_cap import (
    ABOVE_TORQUE_CAP,
    HOLD_MARGIN_PCT,
    TorqueCap,
    cap_statement,
    ceiling_rows,
    torque_cap,
)
from src.decode.throttle_target import UNLIMITED_FROM, air_for_torque
from tests.rom_fixtures import UPREV
from tests.sim_builders import WOT, build_kit_and_image, paired_scenario

MIDRANGE = replace(WOT, rpm=2600.0, maf_gps=80.0)

#: Invented tables: torque rises with air and does not move with rpm; area rises with air;
#: position is the square root of area, about.
_CELLS: Mapping[str, Sequence[int]] = {
    "engine_torque_map": [0x8000 + 250 * c for c in range(16)] * 16,
    "engine_torque_rpm_axis": [8 * r for r in range(16)],
    "engine_torque_air_axis": [min(0xFFFF, 0x1111 * c) for c in range(16)],
    "target_area_air_axis": [0x800 * k for k in range(32)],
    "target_area_curve": [500 * k for k in range(32)],
    "target_area_fine_air_axis": [0xFC00 + 32 * k for k in range(32)],
    "target_area_fine_curve": [1000 + 50 * k for k in range(32)],
    "throttle_area_curve": [50 * k * k for k in range(32)],
    "throttle_area_axis": [100 * k for k in range(32)],
    "fill_rpm_multiplier": [158],
}


@pytest.fixture(scope="module")
def kit_and_image() -> tuple[SimKit, bytes]:
    kit, image = build_kit_and_image()
    out = bytearray(image)
    for table_id, cells in _CELLS.items():
        table = kit.rom_map.table(table_id)
        width = table.size // (table.rows * table.cols)
        at = kit.rom_map.table_address(table, None if table.slot_offset is None else 1)
        raw = b"".join(v.to_bytes(width, "big") for v in cells)
        assert len(raw) == table.size
        out[at : at + table.size] = raw
    return kit, bytes(out)


def _with_cap(kit: SimKit, image: bytes, torque: int, threshold: int = 0) -> bytes:
    out = bytearray(image)
    for table_id, value in (
        ("first_gear_torque_cap", torque),
        ("first_gear_ratio_threshold", threshold),
    ):
        at = kit.rom_map.table_address(kit.rom_map.table(table_id), None)
        out[at : at + 2] = value.to_bytes(2, "big")
    return bytes(out)


def _cap(kit: SimKit, image: bytes) -> TorqueCap:
    found = torque_cap(image, kit.rom_map, kit.model, 1)
    assert found is not None
    return found


def _reasons(result: Any, index: int, name: str) -> set[str]:
    return set(result.points[index]["outputs"][name]["reasons"])


def test_a_higher_cap_opens_the_ceiling_and_full_torque_removes_it(
    kit_and_image: tuple[SimKit, bytes],
) -> None:
    kit, image = kit_and_image
    ceilings = [_cap(kit, _with_cap(kit, image, t)).ceiling_pct(2600.0) for t in (1500, 2000, 2500)]
    assert all(c is not None for c in ceilings)
    assert all(a < b for a, b in pairwise([c for c in ceilings if c is not None]))
    # The map's last column is 3,750: a cap there asks for all the air there is.
    full = _cap(kit, _with_cap(kit, image, 3750))
    assert air_for_torque(full.tables, int(2600 / 3.125), 3750) >= UNLIMITED_FROM
    assert full.ceiling_pct(2600.0) is None


@pytest.mark.parametrize(
    ("threshold", "gears"),
    [(0, "every_gear"), (748, "every_gear"), (3584, "some_gears"), (0x7FFF, "no_gear")],
)
def test_the_ratio_threshold_says_which_gears_the_cap_holds(
    kit_and_image: tuple[SimKit, bytes], threshold: int, gears: str
) -> None:
    kit, image = kit_and_image
    cap = _cap(kit, _with_cap(kit, image, 1500, threshold))
    assert cap.gears == gears
    # Only a cap that acts in every gear can rule a point out: a point states no gear.
    assert cap.holds_out(2600.0, 95.0) == (gears == "every_gear")


def test_the_margin_covers_a_plate_held_at_the_cap(
    kit_and_image: tuple[SimKit, bytes],
) -> None:
    kit, image = kit_and_image
    cap = _cap(kit, _with_cap(kit, image, 2000))
    ceiling = cap.ceiling_pct(2600.0)
    assert ceiling is not None
    assert not cap.holds_out(2600.0, ceiling + 1.35)  # the largest steady read, 2026-12-26
    assert cap.holds_out(2600.0, ceiling + HOLD_MARGIN_PCT + 0.1)


def test_a_cap_edit_is_checked_point_by_point_not_called_unknown(
    kit_and_image: tuple[SimKit, bytes],
) -> None:
    kit, image = kit_and_image
    base = _with_cap(kit, image, 3750)
    cand = _with_cap(kit, image, 1500)
    ceiling = _cap(kit, cand).ceiling_pct(2600.0)
    assert ceiling is not None
    below = replace(MIDRANGE, throttle_pct=ceiling - 5)
    above = replace(MIDRANGE, throttle_pct=ceiling + 10)
    result = run_paired(kit, paired_scenario(kit, base, cand, below, above), base, cand)
    assert result.rom_report["changed_nodes"] == []
    assert not any("unknown_bytes_changed" in r for r in result.unresolved)
    assert _reasons(result, 0, "target_phi") == set()
    assert result.points[0]["outputs"]["target_phi"]["delta"] == 0.0
    for name in OUTPUTS:
        assert ABOVE_TORQUE_CAP in _reasons(result, 1, name), name
    assert any("torque cap differs" in a for a in result.assumptions)


def test_a_first_gear_cap_withholds_nothing_and_says_why(
    kit_and_image: tuple[SimKit, bytes],
) -> None:
    kit, image = kit_and_image
    base, cand = _with_cap(kit, image, 1500, 3584), _with_cap(kit, image, 1500, 0x7FFF)
    result = run_paired(kit, paired_scenario(kit, base, cand, WOT), base, cand)
    assert _reasons(result, 0, "target_phi") == set()
    assert any("a point states no gear" in a for a in result.assumptions)
    assert cap_statement(_cap(kit, base), _cap(kit, base)) is None


def test_a_torque_map_edit_is_the_same_kind_of_change(
    kit_and_image: tuple[SimKit, bytes],
) -> None:
    kit, image = kit_and_image
    cand = bytearray(image)
    at = kit.rom_map.table_address(kit.rom_map.table("engine_torque_map"), 1)
    cand[at + 5] ^= 1
    report = compare_roms(
        image,
        bytes(cand),
        kit.rom_map,
        kit.model,
        kit.model_sha256,
        base_slot=1,
        candidate_slot=1,
        slot_source="test",
    )
    assert {r.byte_class for r in report.ranges} == {"regime_limit"}


def test_the_editor_says_what_a_cap_edit_does(kit_and_image: tuple[SimKit, bytes]) -> None:
    """The ROM Editor and ``rom_sim inspect`` show these messages: a cap edit must not
    read as "reaches no output" and nothing else."""
    kit, image = kit_and_image
    cand = _with_cap(kit, image, 1500)
    report = compare_roms(
        image,
        cand,
        kit.rom_map,
        kit.model,
        kit.model_sha256,
        base_slot=1,
        candidate_slot=1,
        slot_source="test",
        contract=kit.contract,
        mode="conditional_rom_comparison",
    )
    result = classify_edit(
        report,
        rom_map=kit.rom_map,
        model=kit.model,
        contract=kit.contract,
        qualification=plant_qualification(kit.plant),
    )
    assert any(TEXT_LIMIT in m and "torque cap" in m for m in result.messages)


def test_the_report_rows_name_no_limit_as_none(kit_and_image: tuple[SimKit, bytes]) -> None:
    kit, image = kit_and_image
    capped = _cap(kit, _with_cap(kit, image, 1500))
    off = _cap(kit, _with_cap(kit, image, 1500, 5000))
    (row,) = ceiling_rows(off, capped, [2600])
    assert row["base"] is None and row["candidate"] is not None


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        # Throttle held at the cap on 2026-12-26 read 34.9-37.3 % at 2,400 rpm.
        ("ZS44A-Tuned-20261225-4", {2400: 34.1, 2800: 36.0, 4000: 37.7, 5200: 64.3}),
        ("ZS44A-Tuned-20261226-1", {2400: 58.9, 2800: 57.7, 3600: None, 4000: 53.3, 5200: None}),
    ],
)
def test_the_operators_tunes(name: str, expected: dict[int, float | None]) -> None:
    path = UPREV / "Tuned ROMs" / f"{name}.OsirisROM"
    if not path.exists():
        pytest.skip("operator ROM not on this machine")
    kit, _ = build_kit_and_image()
    cap = _cap(kit, Container.parse(path.read_bytes()).decoded())
    assert cap.gears == "every_gear"
    for rpm, pct in expected.items():
        got = cap.ceiling_pct(rpm)
        assert (got is None) == (pct is None), rpm
        assert got is None or got == pytest.approx(pct, abs=0.1), rpm
