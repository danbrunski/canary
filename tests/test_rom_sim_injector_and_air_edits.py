"""What a simulation says of an injector, MAF curve or cam target edit (W13.C4, W12.F4).

The injector words are simulated, and the known answers are the ECM's own arithmetic:
the fuel-pressure word is ``pressure byte x flow scaler >> 8`` and multiplies every
pulse after the base fuel schedule, before the dead time is added; the dead time adds
the same counts at every load. Neither moves the base fuel schedule or target phi. The
MAF curve and the cam target are not simulated: the result names every output they may
move and gives none of them a number.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import numpy as np
import pytest

from src.analysis import rom_editor, sim_cells
from src.analysis.ecu_application import ApplicationModel
from src.analysis.injector_pulse import PULSE_COUNT_MS
from src.analysis.paired_scenarios import (
    NOT_SIMULATED_PREFIX,
    OUTPUT_WORDS,
    OUTPUTS,
    SimKit,
    load_kit,
)
from src.analysis.paired_steady import PULSE_CHAIN_NODE
from src.analysis.rom_effects import _ancestors
from src.analysis.sim_contract import SimulationRefusalError
from src.analysis.sim_montecarlo import MonteCarloResult, run_monte_carlo
from tests.rom_fixtures import PROFILE, bench_conversion_tune
from tests.sim_builders import FC_EDIT, build_kit_and_image, request

UNFLASHED = {"status": "unrecognised", "revision": None, "reference": None}
FUEL_SIDE = ("injector_pulse_ms", "fuel_trim_total_pct", "delivered_lambda", "fuel_per_event_g")
SCALER: dict[str, Any] = {
    "table": "injector_flow_scaler",
    "all": True,
    "scale": 1.05,
    "rounding": "nearest",
}
DEAD: dict[str, Any] = {"table": "injector_dead_time_base", "all": True, "add_raw": 5}
MAF: dict[str, Any] = {"table": "maf_transfer_curve", "cells": [[30, 0]], "set_raw": 30000}
CAM: dict[str, Any] = {"table": "intake_cam_target", "cells": [[3, 3]], "add_raw": -2}
TRIM: dict[str, Any] = {"table": "timing_trim_b", "slot": 1, "cells": [[9, 6]], "set_raw": 41}
#: Rows either side of where this tune starts enriching: both loops are visited.
RPM_EDGES = [1800.0, 2600.0, 4000.0, 4800.0]


@dataclasses.dataclass(frozen=True)
class Tune:
    kit: SimKit
    image: bytes

    def simulate(
        self, monkeypatch: pytest.MonkeyPatch, *edits: dict[str, Any], tamper: Any = None
    ) -> tuple[dict[str, Any], MonteCarloResult]:
        """The editor's answer and the run behind it; ``tamper`` alters the run first."""
        runs: list[MonteCarloResult] = []

        def spy(*args: Any, **kw: Any) -> MonteCarloResult:
            result = run_monte_carlo(*args, **kw)
            if tamper is not None:
                tamper(result)
            runs.append(result)
            return result

        monkeypatch.setattr(rom_editor, "run_monte_carlo", spy)
        body = rom_editor.SimRequest.model_validate(
            request(edits=list(edits), draws=2, rpm_edges=RPM_EDGES)
        )
        out = rom_editor.simulate_edits(self.image, UNFLASHED, body, PROFILE, kit=self.kit)
        return out, runs[0]


@pytest.fixture(scope="module", params=["made_up", "truck"])
def tune(request: pytest.FixtureRequest) -> Tune:
    """A made-up image, and the truck's tune where it is on this machine."""
    if request.param == "made_up":
        return Tune(*build_kit_and_image())
    image = bench_conversion_tune()
    if image is None:
        pytest.skip("the truck's tune is not on this machine")
    return Tune(load_kit(PROFILE), image)


@pytest.fixture(scope="module")
def model() -> ApplicationModel:
    return load_kit(PROFILE).model


def _reach(out: dict[str, Any]) -> dict[str, str]:
    return {k: v["status"] for k, v in out["cells"]["reach"].items() if k in OUTPUTS}


def _open(result: MonteCarloResult) -> np.ndarray:
    pairs: np.ndarray = (result.loop == "open_loop") & result.supported("injector_pulse_ms")
    assert pairs.any()
    return pairs


def _raw(tune: Tune, table_id: str) -> int:
    table = tune.kit.rom_map.table(table_id)
    assert table.offset is not None
    return int.from_bytes(tune.image[table.offset : table.offset + table.size], "big")


def _dead_ms(tune: Tune) -> float:
    """At the request's 14.0 V the slope term is zero, so the dead time is the base byte."""
    return _raw(tune, "injector_dead_time_base") * PULSE_COUNT_MS


def _still(result: MonteCarloResult) -> None:
    for name in ("base_fuel_schedule", "target_phi"):
        a, b = result.base[name], result.candidate[name]
        assert np.isfinite(a).any() and np.array_equal(a, b, equal_nan=True), name


def test_a_scaler_edit_scales_every_pulse_before_dead_time(
    tune: Tune, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, result = tune.simulate(monkeypatch, SCALER)
    assert _reach(out) == {
        "base_fuel_schedule": "not_reached",
        "target_phi": "not_reached",
        **dict.fromkeys(FUEL_SIDE, "reached"),
    }
    assert "rom:edited:fuel_pressure_correction" in out["cells"]["reach"][FUEL_SIDE[0]]["basis"]
    assert not any(c.startswith(NOT_SIMULATED_PREFIX) for c in out["caveats"])
    _still(result)
    old = _raw(tune, "injector_flow_scaler")
    ratio = round(old * 1.05) / old
    dead = _dead_ms(tune)
    pairs = _open(result)
    base = result.base["injector_pulse_ms"][pairs] - dead
    cand = result.candidate["injector_pulse_ms"][pairs] - dead
    # The word truncates at two shifts on each side: two pulse counts at most.
    assert np.abs(cand - base * ratio).max() <= 2 * PULSE_COUNT_MS
    assert (cand > base).all()
    # Closed loop holds the pulse and the trim takes the change: (100 + trim) / ratio.
    closed = (result.loop == "closed_loop") & result.supported("fuel_trim_total_pct")
    if closed.any():
        assert np.array_equal(
            result.base["injector_pulse_ms"][closed], result.candidate["injector_pulse_ms"][closed]
        )
        trims = [s["fuel_trim_total_pct"][closed] for s in (result.base, result.candidate)]
        assert np.allclose(100 + trims[1], (100 + trims[0]) / ratio, atol=0.15)


def test_a_dead_time_edit_adds_the_same_to_every_pulse(
    tune: Tune, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, result = tune.simulate(monkeypatch, DEAD)
    assert _reach(out)["injector_pulse_ms"] == "reached"
    assert _reach(out)["base_fuel_schedule"] == _reach(out)["target_phi"] == "not_reached"
    _still(result)
    pairs = _open(result)
    base = result.base["injector_pulse_ms"][pairs]
    assert len(np.unique(base)) > 1  # more than one load
    moved = result.candidate["injector_pulse_ms"][pairs] - base
    assert moved == pytest.approx(np.full(moved.shape, 5 * PULSE_COUNT_MS))


def test_a_scaler_and_a_fuel_comp_edit_each_do_their_own_part(
    tune: Tune, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, both = tune.simulate(monkeypatch, SCALER, FC_EDIT)
    _, fuel = tune.simulate(monkeypatch, FC_EDIT)
    assert set(_reach(out).values()) == {"reached"}
    # The scaler leaves the base fuel schedule to the Fuel Comp edit.
    for name in ("base_fuel_schedule", "target_phi"):
        assert np.array_equal(both.candidate[name], fuel.candidate[name], equal_nan=True)
    moved = both.candidate["base_fuel_schedule"] != both.base["base_fuel_schedule"]
    assert moved.any()
    pairs = _open(both)
    assert (
        both.candidate["injector_pulse_ms"][pairs] > fuel.candidate["injector_pulse_ms"][pairs]
    ).all()


@pytest.mark.parametrize(
    ("edit", "output"),
    [(SCALER, "base_fuel_schedule"), (SCALER, "target_phi"), (TRIM, "injector_pulse_ms")],
)
def test_the_check_still_refuses_an_output_that_moves_when_the_edit_cannot_reach_it(
    monkeypatch: pytest.MonkeyPatch, edit: dict[str, Any], output: str
) -> None:
    tune = Tune(*build_kit_and_image())

    def move_one(result: MonteCarloResult) -> None:
        at = tuple(np.argwhere(np.isfinite(result.candidate[output]))[0])
        result.candidate[output][at] += 1.0

    with pytest.raises(SimulationRefusalError) as refused:
        tune.simulate(monkeypatch, edit, tamper=move_one)
    assert refused.value.reason == "reach_contradicted"
    assert output in refused.value.message


@pytest.mark.parametrize("extra", [(), (FC_EDIT,)], ids=["alone", "with_fuel_comp"])
@pytest.mark.parametrize("edit", [MAF, CAM], ids=["maf", "cam"])
def test_a_maf_curve_or_cam_edit_is_said_to_be_not_simulated(
    tune: Tune,
    monkeypatch: pytest.MonkeyPatch,
    edit: dict[str, Any],
    extra: tuple[dict[str, Any], ...],
) -> None:
    out, result = tune.simulate(monkeypatch, edit, *extra)
    said = [c for c in out["caveats"] if c.startswith(NOT_SIMULATED_PREFIX)]
    assert said == out["caveats"][:1] == out["cells"]["caveats"][:1]
    assert f"({edit['table']})" in said[0] and "not 'no change'" in said[0]
    for words in (*OUTPUT_WORDS.values(), "ignition timing"):
        assert words in said[0]
    # Per output: no number, no zero, and never a status that reads as "no change".
    for name in OUTPUTS:
        assert out["coverage"][name] == 0.0
        assert not np.isfinite(result.candidate[name]).any()
        assert set(out["cells"]["status_counts"][name]) == {"unsupported", "no_points"}
    assert set(_reach(out).values()) == {"reached"}
    assert out["ignition_timing"]["status"] == "unevaluable"
    assert "cells" not in out["ignition_timing"]
    assert {o["status"] for p in out["ignition_timing"]["points"] for o in p["outcomes"]} == {
        "unevaluable"
    }


def test_only_the_edit_with_no_number_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    tune = Tune(*build_kit_and_image())
    others = [SCALER, FC_EDIT, {"table": "k_constant", "slot": 1, "all": True, "add_raw": 100}]
    out, _ = tune.simulate(monkeypatch, *others, MAF)
    said = [c for c in out["caveats"] if c.startswith(NOT_SIMULATED_PREFIX)]
    assert len(said) == 1 and "(maf_transfer_curve)" in said[0]
    out, _ = tune.simulate(monkeypatch, *others)
    assert not any(c.startswith(NOT_SIMULATED_PREFIX) for c in out["caveats"])


@pytest.mark.parametrize("edit", [SCALER, DEAD], ids=["scaler", "dead_time"])
def test_the_preview_says_an_injector_edit_reaches_the_pulse(edit: dict[str, Any]) -> None:
    """It used to say "the edit reaches no output"."""
    kit, image = build_kit_and_image()
    preview = rom_editor.preview_edits(image, UNFLASHED, "injector", [edit], PROFILE, kit=kit)
    rows = {o["output"]: o for o in preview["levers"]["outputs"]}
    (lever,) = preview["levers"]["levers"]
    for name in FUEL_SIDE:
        assert rows[name]["status"] == "reached" and rows[name]["levers"] == [lever["label"]]
    assert not rows["base_fuel_schedule_word"]["reached"]
    assert not rows["target_equiv_ratio"]["reached"]
    assert not any("reaches no output" in m for m in preview["levers"]["messages"])


def test_every_node_only_the_pulse_rests_on_is_computed(model: ApplicationModel) -> None:
    """No model output is downstream of these nodes, so the run's gate cannot withhold
    for one that is not computed: an edit there would read as "unchanged"."""
    traced = {n for o in model.outputs for n in _ancestors(model, o.written_by)}
    own = _ancestors(model, PULSE_CHAIN_NODE) - traced
    assert {"fuel_pressure_correction", "injector_dead_time", PULSE_CHAIN_NODE} <= own
    assert {model.node(n).twin for n in own} == {"implemented"}


def test_every_output_has_words() -> None:
    assert tuple(OUTPUT_WORDS) == OUTPUTS == tuple(sim_cells.ROM_DEPENDENCIES)
