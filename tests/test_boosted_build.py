"""What the simulator checks for the supercharged tunes: the rev limiter at
every point, a change that moves only timing, and an engine no plant describes.

Synthetic images (``tests/sim_builders.paired_image``); no ROM bytes."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from src.analysis.paired_scenarios import (
    PLANT_HARDWARE_MISMATCH,
    PLANT_OUTPUTS,
    SimKit,
    run_paired,
)
from src.analysis.paired_steady import REV_LIMITER_CUTS, REV_LIMITER_TABLE
from tests.sim_builders import WOT, build_kit_and_image, paired_scenario

MIDRANGE = replace(WOT, rpm=2600.0, maf_gps=80.0)


@pytest.fixture(scope="module")
def kit_and_image() -> tuple[SimKit, bytes]:
    return build_kit_and_image()


def _with_cut(kit: SimKit, image: bytes, rpm: float) -> bytes:
    table = kit.rom_map.table(REV_LIMITER_TABLE)
    at = kit.rom_map.table_address(table, 1)
    out = bytearray(image)
    for k in range(4):
        out[at + 2 * k : at + 2 * k + 2] = int((rpm - 100 * k) / 12.5).to_bytes(2, "big")
    return bytes(out)


def _reasons(result: Any, index: int, name: str) -> set[str]:
    return set(result.points[index]["outputs"][name]["reasons"])


def test_a_lower_rev_limit_is_answered_below_it_and_refused_above(
    kit_and_image: tuple[SimKit, bytes],
) -> None:
    kit, image = kit_and_image
    cand = _with_cut(kit, image, 4500.0)
    result = run_paired(kit, paired_scenario(kit, image, cand, MIDRANGE, WOT), image, cand)
    assert result.rom_report["changed_nodes"] == []
    assert not any("unknown_bytes_changed" in r for r in result.unresolved)
    assert _reasons(result, 0, "target_phi") == set()
    # WOT is 4,800 rpm: airflow is still an answer there, fuel is not.
    assert _reasons(result, 1, "base_fuel_schedule") == set()
    for name in ("target_phi", "injector_pulse_ms", *PLANT_OUTPUTS):
        assert REV_LIMITER_CUTS in _reasons(result, 1, name), name


def test_the_hold_limit_leaves_the_steady_answer_supported_and_says_so(
    kit_and_image: tuple[SimKit, bytes],
) -> None:
    kit, image = kit_and_image
    cand = bytearray(image)
    cand[0x8794] = 0
    result = run_paired(kit, paired_scenario(kit, image, bytes(cand), MIDRANGE), image, bytes(cand))
    phi = result.points[0]["outputs"]["target_phi"]
    assert phi["status"] == "supported" and phi["delta"] == 0.0
    assert any("never where" in a for a in result.assumptions)


def test_an_engine_no_plant_was_identified_on_keeps_ecu_answers_only(
    kit_and_image: tuple[SimKit, bytes],
) -> None:
    kit, image = kit_and_image
    base = paired_scenario(kit, image, image, MIDRANGE)
    build = "supercharged_2026_12"
    blown = replace(kit, build_of_image={base.base.image_sha256: build})
    result = run_paired(blown, base, image, image)
    for name in ("base_fuel_schedule", "target_phi", "injector_pulse_ms"):
        assert _reasons(result, 0, name) == set(), name
    for name in PLANT_OUTPUTS:
        assert f"base_{PLANT_HARDWARE_MISMATCH}:{build}" in _reasons(result, 0, name), name
    # The pump-only build names the plant's own as its stand-in.
    aero = "na_stock_injectors_aeromotive_pump_2026_10"
    old = replace(kit, build_of_image={base.base.image_sha256: aero})
    result = run_paired(old, base, image, image)
    assert not any(PLANT_HARDWARE_MISMATCH in r for r in _reasons(result, 0, "delivered_lambda"))
