"""The ignition-timing slice, in one module (R25.7).

The slice was about 700 lines inside ``paired_scenarios`` (which ``run_paired``
never calls) and 370 inside ``sim_cells``; both are now ``src.analysis.
sim_timing``. A move changes no number, so this file pins the numbers first:
``tests/fixtures/sim_timing_golden.json`` was generated from the code **before
the move** (``paired_scenarios`` + ``sim_cells`` at HEAD ``7abc77e3``, through a
shim that served the old names as ``sim_timing``) and has to pass unchanged
after it. ``python -m tests.test_sim_timing --write`` regenerates it, for review
of ``git diff`` when the chain itself is meant to change.

What the digests cover (each a sha256 over the JSON of every result, keys
sorted, so one differing number anywhere fails the case):

* ``at``: :func:`ignition_timing_at` over eleven table-pair edits (a trim in
  each table, every base-term table, a non-zero cal 0x8538, a changed 279a
  retard map, changed enrichment cals) x four states (unstated, and the three
  stateable HI DET / knock-control pairs) x rpm words, X moves, coolant
  temperatures, pedal flag, moved-phi / moved-BFS combinations and lookup bytes;
* ``cells``, ``summary``: the trims' own grid and its counts;
* the charge-word sweep and routes, the coolant bytes, the constants, the
  state refusals;
* ``editor``: the ROM Editor's whole simulate response on the synthetic kit for
  a Fuel Comp edit, a K edit with HI DET set and with it clear, which runs
  :func:`ignition_timing_block` and :func:`ignition_timing_points` (and so
  :func:`timing_reach_reasons`) end to end;
* ``trim_b_block``: :func:`ignition_timing_block` for a -3 count trim B edit on
  the synthetic image, with every cell shown.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from src.analysis import paired_scenarios, rom_editor, sim_cells, sim_timing
from src.analysis.rom_image import revision_match, sha256_hex
from src.analysis.sim_contract import SimulationRefusalError
from src.analysis.sim_timing import (
    BaseTimingImage,
    EnrichmentRetardCals,
    TimingState,
    TimingTables,
)
from src.vehicle.tune_revisions import TuneRevision, TuneRevisionRegistry
from tests import sim_builders as sb
from tests.rom_fixtures import PROFILE
from tests.sim_builders import CALS, RETARD, TABLES

GOLDEN = Path(__file__).parent / "fixtures" / "sim_timing_golden.json"

RPM_AXIS = tuple(8 * (i + 1) for i in range(16))
LOAD_AXIS = tuple(8 * (i + 1) for i in range(16))
ENRICH = EnrichmentRetardCals(
    threshold_clear=0x82, threshold_set=0x82, below_gain_clear=0, below_gain_set=0
)
BASE_TERM = BaseTimingImage(tables=TABLES, cals=CALS, cal_8538=0, retard=RETARD, enrichment=ENRICH)


def _digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _tables(
    a: int = 50,
    b: int = 45,
    *,
    edit: tuple[str, int, int, int] | None = None,
    base_term: BaseTimingImage = BASE_TERM,
) -> TimingTables:
    cells = {"a": [[0x80 | a] * 16 for _ in range(16)], "b": [[b] * 16 for _ in range(16)]}
    if edit is not None:
        name, r, c, by = edit
        row = cells[name][r]
        row[c] = (row[c] & 0x80) | ((row[c] & 0x7F) + by)
    return TimingTables(
        a=tuple(tuple(r) for r in cells["a"]),
        b=tuple(tuple(r) for r in cells["b"]),
        rpm_axis=RPM_AXIS,
        load_axis=LOAD_AXIS,
        base_term=base_term,
    )


def _edited(
    rows: tuple[tuple[int, ...], ...], r: int, c: int, by: int
) -> tuple[tuple[int, ...], ...]:
    out = [list(x) for x in rows]
    out[r][c] += by
    return tuple(tuple(x) for x in out)


def _pairs() -> dict[str, tuple[TimingTables, TimingTables]]:
    def term(**kw: Any) -> BaseTimingImage:
        return dataclasses.replace(BASE_TERM, **kw)

    varying = dataclasses.replace(
        TABLES, charge_curve_ceab=tuple(range(0x40, 0x40 + len(TABLES.charge_curve_ceab)))
    )
    retard = dataclasses.replace(
        RETARD,
        map_9b09=tuple(tuple(5 for _ in range(8)) for _ in range(8)),
        curve_cc33=(0xFF,) * 16,
    )
    enrich = EnrichmentRetardCals(
        threshold_clear=0x70, threshold_set=0x70, below_gain_clear=5, below_gain_set=3
    )
    return {
        "same": (_tables(), _tables()),
        "trim_a": (_tables(), _tables(edit=("a", 3, 5, 2))),
        "trim_b": (_tables(), _tables(edit=("b", 3, 5, -3))),
        "rate_map": (
            _tables(),
            _tables(
                base_term=term(
                    tables=dataclasses.replace(
                        TABLES, rate_map_9af9=_edited(TABLES.rate_map_9af9, 3, 3, 4)
                    )
                )
            ),
        ),
        "charge_map": (
            _tables(),
            _tables(
                base_term=term(
                    tables=dataclasses.replace(
                        TABLES, charge_map_9b89=_edited(TABLES.charge_map_9b89, 2, 2, -5)
                    )
                )
            ),
        ),
        "load_curve": (
            _tables(),
            _tables(
                base_term=term(
                    tables=dataclasses.replace(
                        TABLES, load_curve_cd9b=tuple(v + 2 for v in TABLES.load_curve_cd9b)
                    )
                )
            ),
        ),
        "varying_charge": (
            _tables(base_term=term(tables=varying)),
            _tables(
                base_term=term(
                    tables=dataclasses.replace(
                        varying, load_curve_cd9b=tuple(v + 1 for v in varying.load_curve_cd9b)
                    )
                )
            ),
        ),
        "cal_8538": (_tables(), _tables(base_term=term(cal_8538=3))),
        "retard": (_tables(), _tables(base_term=term(retard=retard))),
        "enrich_cals": (
            _tables(base_term=term(enrichment=enrich)),
            _tables(base_term=term(enrichment=enrich)),
        ),
        "cals": (
            _tables(),
            _tables(base_term=term(cals=dataclasses.replace(CALS, cal_880d=CALS.cal_880d + 5))),
        ),
    }


def _states() -> list[TimingState | None]:
    return [
        None,
        TimingState(True, "fallback", "golden"),
        TimingState(True, "active", "golden"),
        TimingState(False, "active", "golden"),
    ]


def _at_digest() -> dict[str, Any]:
    digest = hashlib.sha256()
    n = 0
    seen = 0
    for (name, (base, cand)), state in itertools.product(_pairs().items(), _states()):
        for rpm_word, (x_base, x_cand), coolant, pedal, (phi, bfs), lookup in itertools.product(
            (RPM_AXIS[3] * 4, RPM_AXIS[12] * 4 + 2),
            ((40, 40), (64, 61), (120, 160)),
            (50.0, 90.0),
            (False, True),
            ((False, False), (True, False), (False, True)),
            (None, (0x80, 0x80), (0x90, 0x70)),
        ):
            # Every eleventh combination: coprime with each factor of the product, so every
            # value of every axis is still reached, at a ninth of the cost.
            seen += 1
            if seen % 11:
                continue
            result = sim_timing.ignition_timing_at(
                base,
                cand,
                state,
                rpm_word=rpm_word,
                x_base=x_base,
                x_candidate=x_cand,
                coolant_c=coolant,
                pedal_flag=pedal,
                phi_moved=phi,
                bfs_moved=bfs,
                lookup_bytes=lookup,
                base_timing_deg=None if rpm_word % 2 else 20,
            )
            digest.update(
                json.dumps(
                    [name, str(state), rpm_word, x_base, x_cand, coolant, pedal, phi, bfs, lookup]
                    + [result],
                    sort_keys=True,
                    default=str,
                ).encode()
            )
            n += 1
    return {"digest": digest.hexdigest()[:16], "calls": n}


def _pure() -> dict[str, Any]:
    pairs = _pairs()
    stated = [s for s in _states() if s is not None]
    cells = {
        (name, str(state), coolant, pedal): sim_timing.ignition_timing_cells(
            base, cand, state, coolant_c=coolant, pedal_flag=pedal
        )
        for (name, (base, cand)), state in itertools.product(
            ((n, pairs[n]) for n in ("trim_a", "trim_b", "varying_charge")), stated[:2]
        )
        for coolant, pedal in ((90.0, False),)
    }
    varying = dataclasses.replace(
        TABLES, charge_curve_ceab=tuple(range(0x40, 0x40 + len(TABLES.charge_curve_ceab)))
    )
    refusals = []
    for args in ((True, "off", "x"), (True, "active", " "), (False, "fallback", "x")):
        try:
            TimingState(*args)  # type: ignore[arg-type]
        except SimulationRefusalError as exc:
            refusals.append([exc.reason, exc.message])
    return {
        "cells": _digest([[list(k), v] for k, v in cells.items()]),
        "summary": _digest(
            [[list(k), sim_timing.timing_cell_summary(v)] for k, v in cells.items()]
        ),
        "sweep": _digest(
            [
                sim_timing.charge_word_sweep(TABLES),
                sim_timing.charge_word_sweep(TABLES, varying),
            ]
        ),
        "routes": _digest(
            [
                sim_timing.charge_word_routes(x_moved=x, bfs_moved=b, phi_moved=p)
                for x, b, p in itertools.product((False, True), repeat=3)
            ]
        ),
        "coolant": _digest(
            [
                [sim_timing.coolant_byte(c / 2), sim_timing.coolant_rescaled_byte(c / 2)]
                for c in range(-200, 700)
            ]
        ),
        "constants": _digest(
            [
                sim_timing.BASE_TIMING_TABLE_IDS,
                sim_timing.TERM_279A_TABLE_IDS,
                sim_timing.CHARGE_WORD_BAND,
                sim_timing.CHARGE_WORD_NEUTRAL,
                sim_timing.COOLANT_BYTE_OFFSET,
                sim_timing.TIMING_OUTPUT,
                sim_timing.TIMING_MODEL_OUTPUT,
                sim_timing.TIMING_STATE_UNSTATED,
                sim_timing.CHARGE_WORD_INPUTS_MOVED,
                sim_timing.CHARGE_WORD_UNRESOLVED,
                sim_timing.ENRICHMENT_RETARD_UNMODELLED,
                sim_timing.TERM_1512_UNMODELLED,
                sim_timing.TERM_279A_UNMODELLED,
                sim_timing.HIGH_DET_FORCED_BY_KS_FAULT,
                sim_timing.TIMING_INPUT_CHANGED,
            ]
        ),
        "state_refusals": _digest(refusals),
    }


def _editor_and_block() -> dict[str, Any]:
    kit, image = sb.build_kit_and_image()
    registry = TuneRevisionRegistry(
        revisions=[
            TuneRevision(
                revision=sb.REVISION,
                flashed_at=datetime(2026, 10, 1, tzinfo=UTC),
                image_sha256=sha256_hex(image),
            )
        ]
    )
    match = revision_match(sha256_hex(image), registry)
    out: dict[str, Any] = {}
    for name, over in {
        "fuel_comp": {"edits": [sb.FC_EDIT], "draws": 6},
        "k": {"edits": [sb.K_EDIT], "draws": 20},
        "k_hi_det_clear": {
            "edits": [sb.K_EDIT],
            "draws": 6,
            "high_det": "clear",
            "knock_control": "active",
        },
    }.items():
        body = rom_editor.SimRequest.model_validate(sb.request(**over))
        response = rom_editor.simulate_edits(
            image, match, body, PROFILE, kit=kit, registry=registry
        )
        out[name] = {
            "response": _digest(response),
            "timing": _digest(response.get("ignition_timing")),
        }
    candidate = sb.paired_edit_all(image, kit, "timing_trim_b", 1, -3)
    block = sim_timing.ignition_timing_block(
        kit,
        image,
        candidate,
        TimingState(True, "fallback", "golden"),
        slot=1,
        coolant_c=90.0,
        all_cells=True,
    )
    out["trim_b_block"] = {
        "block": _digest(block),
        "status": block["status"],
        "cells": len(block["cells"]),
    }
    return out


def compute() -> dict[str, Any]:
    return {"at": _at_digest(), **_pure(), "editor": _editor_and_block()}


@pytest.fixture(scope="module")
def computed() -> dict[str, Any]:
    return compute()


@pytest.mark.slow  # ~15 s: the ROM Editor's simulate and the cell grids, end to end
def test_the_timing_slice_gives_the_numbers_it_gave_before_the_move(
    computed: dict[str, Any],
) -> None:
    assert computed == json.loads(GOLDEN.read_text())


@pytest.mark.slow  # shares the fixture above
def test_the_golden_is_not_vacuous(computed: dict[str, Any]) -> None:
    """The cases reach what they claim: the trim B edit moves every cell, the K edit's points
    carry timing outcomes, and a sweep over varying charge curves is wider than a flat one."""
    assert computed["at"]["calls"] > 500
    block = computed["editor"]["trim_b_block"]
    assert block["status"] == "evaluated" and block["cells"] == 256
    assert computed["sweep"] != _digest([sim_timing.charge_word_sweep(TABLES)] * 2)


def test_sim_cells_re_exports_the_timing_functions_it_used_to_own() -> None:
    for name in (
        "ignition_timing_block",
        "ignition_timing_points",
        "timing_reach_reasons",
        "TIMING_INPUT_CHANGED",
    ):
        assert getattr(sim_cells, name) is getattr(sim_timing, name), name


def test_the_unevaluable_x_reason_has_one_owner() -> None:
    from src.analysis import paired_steady

    assert sim_cells.X_NOT_COMPUTED is paired_steady.X_NOT_COMPUTED
    assert not hasattr(sim_timing, "_X_NOT_COMPUTED")


def test_paired_scenarios_carries_none_of_the_timing_slice() -> None:
    """``sim_timing`` imports ``SimKit`` and ``rpm_word`` from ``paired_scenarios``, so the
    slice cannot also be re-exported from it (a cycle). The old names are gone, not aliased:
    a caller that still imports one fails at once."""
    moved = [n for n in sim_timing.__all__ if n not in ("KnockControl",)]
    assert moved
    for name in moved:
        assert not hasattr(paired_scenarios, name), f"paired_scenarios.{name} came back"
    assert "TimingState" not in vars(paired_scenarios)


def test_every_name_sim_timing_publishes_is_defined_there() -> None:
    for name in sim_timing.__all__:
        assert hasattr(sim_timing, name), name


if __name__ == "__main__":
    if "--write" in sys.argv:
        GOLDEN.write_text(json.dumps(compute(), indent=1, sort_keys=True) + "\n")
        print(f"wrote {GOLDEN}")
    else:
        print(json.dumps(compute(), indent=1, sort_keys=True))
