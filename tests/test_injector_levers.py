"""E09.9: the injector constants are ROM levers in the paired simulator.

An edit to the injector-flow scaler (``0x9254``), the dead-time words
(``0x8C41``/``0x84F2``), the rail reference (``0x8A89``) or the short-pulse
words (``0x9120``-``0x9126``) changes the pulse the ECU commands at the *same*
injectors: the application model's injector nodes read them, so the change is
traced (never an unknown byte), reaches no load axis, and the plant meters the
new pulse through the hardware configuration's injector. New injectors are a
hardware configuration, never an edit. The short-pulse linearisation is
decoded and applied (F01.4), so ``short_pulse_undecoded`` no longer appears on
the paired path; the plant's own identified floor is named instead.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from src.analysis import rom_editor
from src.analysis.injector_pulse import INJECTOR_TABLES, PULSE_COUNT_MS, SHORT_PULSE_TABLES
from src.analysis.paired_scenarios import (
    SHORT_PULSE_BELOW_PLANT_FLOOR,
    SHORT_PULSE_UNDECODED,
    OperatingPoint,
    PairedResult,
    SimKit,
    run_paired,
)
from src.analysis.rom_effects import CellEdit, make_candidate
from tests.rom_fixtures import PROFILE
from tests.sim_builders import CRUISE, WOT, paired_scenario
from tests.sim_builders import kit_and_image as kit_and_image  # noqa: F401 - fixture
from tests.sim_builders import matched as matched  # noqa: F401 - fixture
from tests.sim_builders import registry as registry  # noqa: F401 - fixture

#: Open loop on a short pulse (E08.3's P_SHORT): about 1.0 ms metered.
SHORT = dataclasses.replace(WOT, maf_gps=12.0, map_kpa=25.0, throttle_pct=8.0)
#: Shorter still: below the plant's 1.0 ms identified floor.
SHORTER = dataclasses.replace(WOT, maf_gps=10.5, map_kpa=25.0, throttle_pct=8.0)
#: Ts at 14.0 V on the ZS44A words, counts.
TS_14V = 47


def _edit(kit: SimKit, image: bytes, table_id: str, raw: int) -> bytes:
    return make_candidate(
        image, kit.rom_map, [CellEdit(table_id, 0, 0, raw, slot=None)], base_label="synthetic"
    ).image


def _run(kit: SimKit, base: bytes, cand: bytes, *points: OperatingPoint) -> PairedResult:
    return run_paired(kit, paired_scenario(kit, base, cand, *points), base, cand)


def _out(result: PairedResult, index: int, name: str) -> dict[str, Any]:
    out: dict[str, Any] = result.points[index]["outputs"][name]
    return out


def _reasons(o: dict[str, Any]) -> set[str]:
    return set(o["reasons"])


def test_a_scaler_edit_moves_every_pulse_by_its_ratio_and_no_load_axis(
    kit_and_image: tuple[SimKit, bytes],
) -> None:
    """Accept (E09.9): x1.1 on 0x9254 moves every metered pulse x1.1 and no
    load axis. BFS and target phi are unchanged and supported; the change is
    consumed by the fuel-pressure correction node only, reaching no
    application-model output; the result states the edit-vs-hardware
    distinction."""
    kit, image = kit_and_image
    cand = _edit(kit, image, "injector_flow_scaler", round(10601 * 1.1))
    result = _run(kit, image, cand, WOT, SHORT)
    report = result.rom_report
    assert report["changed_nodes"] == ["fuel_pressure_correction"]
    assert all(o["status"] == "unchanged" for o in report["outputs"].values())
    assert not any(r.startswith("rom:") for r in result.unresolved)
    for index in range(2):
        for name in ("base_fuel_schedule", "target_phi"):
            o = _out(result, index, name)
            assert o["status"] == "supported" and o["delta"] == 0.0, (index, name)
        pulse = _out(result, index, "injector_pulse_ms")
        assert pulse["status"] == "supported"
        ts_ms = TS_14V * PULSE_COUNT_MS
        ratio = (pulse["candidate"] - ts_ms) / (pulse["base"] - ts_ms)
        # Integer chain: within one count of the metered part either way.
        assert ratio == pytest.approx(1.1, abs=2 * PULSE_COUNT_MS / (pulse["base"] - ts_ms))
        lam = _out(result, index, "delivered_lambda")
        assert lam["status"] == "supported" and lam["candidate"] < lam["base"]
    assert any("same injectors" in a for a in result.assumptions)


def test_an_unmapped_neighbour_byte_is_an_unknown_change_not_a_lever(
    kit_and_image: tuple[SimKit, bytes],
) -> None:
    """Negative control: the byte after the scaler is not a mapped word, so
    the same kind of edit there is ``unknown`` and gates every output."""
    kit, image = kit_and_image
    cand = bytearray(image)
    cand[0x9256] ^= 0x40
    result = _run(kit, image, bytes(cand), WOT)
    assert result.rom_report["changed_nodes"] == []
    assert "rom:unknown_bytes_changed" in _reasons(_out(result, 0, "injector_pulse_ms"))
    assert not any("same injectors" in a for a in result.assumptions)


def test_a_dead_time_edit_moves_the_command_not_the_injector(
    kit_and_image: tuple[SimKit, bytes],
) -> None:
    """+10 counts on 0x8C41: the commanded pulse grows 0.10 ms at 14.0 V, the
    plant's injector latency (the hardware configuration's) does not, so open
    loop delivers more fuel. Closed loop the trim absorbs it: the same pulse,
    a lower trim."""
    kit, image = kit_and_image
    cand = _edit(kit, image, "injector_dead_time_base", TS_14V + 10)
    result = _run(kit, image, cand, WOT, CRUISE)
    assert result.rom_report["changed_nodes"] == ["injector_dead_time"]
    wot = _out(result, 0, "injector_pulse_ms")
    assert wot["candidate"] - wot["base"] == pytest.approx(10 * PULSE_COUNT_MS)
    lam = _out(result, 0, "delivered_lambda")
    assert lam["candidate"] < lam["base"]
    cruise = _out(result, 1, "injector_pulse_ms")
    assert cruise["candidate"] == cruise["base"]
    trim = _out(result, 1, "fuel_trim_total_pct")
    assert trim["candidate"] < trim["base"]
    assert _out(result, 1, "delivered_lambda")["delta"] == 0.0


def test_the_short_pulse_decode_lifts_short_pulse_undecoded(
    kit_and_image: tuple[SimKit, bytes],
) -> None:
    """F01.4 follow-on: the paired path reads the short-pulse words, so no
    output says the correction is undecoded. Below the frozen plant's
    identified floor the plant outputs name that floor instead; above it a
    short pulse is supported. A short-pulse edit is a lever: it lengthens the
    plant's metered pulse and leaves the DID word (``injector_pulse_ms``)."""
    kit, image = kit_and_image
    result = _run(kit, image, image, SHORT, SHORTER)
    every = {r for p in result.points for o in p["outputs"].values() for r in _reasons(o)}
    assert SHORT_PULSE_UNDECODED not in every
    assert _out(result, 0, "delivered_lambda")["status"] == "supported"
    assert SHORT_PULSE_BELOW_PLANT_FLOOR in _reasons(_out(result, 1, "delivered_lambda"))
    # Offset B x2: term B lifts short pulses further; the DID word does not move.
    cand = _edit(kit, image, "short_pulse_offset_b", 2 * 959)
    edited = _run(kit, image, cand, SHORT)
    assert edited.rom_report["changed_nodes"] == ["injector_short_pulse"]
    assert _out(edited, 0, "injector_pulse_ms")["delta"] == 0.0
    lam = _out(edited, 0, "delivered_lambda")
    assert lam["candidate"] < lam["base"]


@pytest.mark.parametrize("table_id", [*INJECTOR_TABLES.values(), *SHORT_PULSE_TABLES])
def test_the_rom_editor_takes_an_edit_to_each_injector_constant(
    kit_and_image: tuple[SimKit, bytes], matched: dict[str, Any], table_id: str
) -> None:
    """Editable on the page: the editor's preview (the page's backend) takes
    a x1.1 edit to each word, unrefused, and reports the edited cell."""
    kit, image = kit_and_image
    edit = {"table": table_id, "all": True, "scale": 1.1, "rounding": "nearest"}
    preview = rom_editor.preview_edits(image, matched, "injector", [edit], PROFILE, kit=kit)
    assert [e["lever"] for e in preview["levers"]["levers"]] == [table_id]
