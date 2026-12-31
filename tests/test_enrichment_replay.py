"""The enrichment stage stepped in time (``src/analysis/enrichment_replay.py``).

Synthetic (code): traces whose answer follows from the decoded integers. The
step period itself was measured on the truck; its evidence is the contract's
``ecu_enrichment_timer`` clock, not this file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pytest

from src.analysis.enrichment_replay import (
    EnrichmentReplayRefusalError,
    EnrichmentTrace,
    replay_enrichment,
)
from src.analysis.nissan_1zs44a_state_models import (
    MULTIPLIER_ONE,
    EnrichmentInputs,
    EnrichmentLatches,
    EnrichmentState,
    MultiplierState,
    enrichment_multiplier,
    enrichment_step,
)
from src.analysis.sim_contract import load_contract

STEP: float = next(
    c.period_s or 0.0
    for c in load_contract(Path("data/nissan-xterra-2008"))[0].clocks
    if c.id == "ecu_enrichment_timer"
)


def _pull(rpm: float, hold: int, *, lookup: int = 154, **changes: Any) -> EnrichmentTrace:
    """One second at 14.7:1, then ``lookup``/128 held for nine."""
    kwargs: dict[str, Any] = {
        "lookup_at": [0.0, 1.0, 1.001, 10.0],
        "lookup_phi": [1.0, 1.0, lookup / 128, lookup / 128],
        "rpm_at": [0.0, 10.0],
        "rpm": [rpm, rpm],
        "step_s": STEP,
        "hold_limit": hold,
        "coolant_c": 85.0,
        "full_throttle_switch": False,
    }
    return replay_enrichment(**{**kwargs, **changes})


def _rich_from(trace: EnrichmentTrace) -> float:
    """Seconds after the request that the command first leaves 14.7:1."""
    return float(trace.at[np.argmax(trace.phi > 1.0)] - 1.0)


def test_the_stock_hold_delays_a_midrange_request_about_three_seconds() -> None:
    assert _rich_from(_pull(2600, 25)) == pytest.approx(30 * STEP, abs=2 * STEP)


def test_hold_zero_delivers_at_once_and_ramps_to_the_table() -> None:
    trace = _pull(2600, 0)
    assert _rich_from(trace) <= 2 * STEP
    assert trace.phi[-1] == trace.asked[-1] == 154 / 128
    assert trace.seconds_short(0.05) < _pull(2600, 25).seconds_short(0.05) - 2.5


def _settled(hold: int, rpm_coarse: int, lookup: int) -> int:
    """The multiplier once a held request stops changing anything."""
    state = EnrichmentState(
        latches=EnrichmentLatches(True, False, False, False, True),
        commit_flag=False,
        timer_1742=0,
        timer_1744=0,
        timer_1746=0,
        timer_1748=0,
        committed=1,
    )
    m = MultiplierState(MULTIPLIER_ONE, at_lookup=True)
    inputs = EnrichmentInputs(
        coolant=135,
        rpm_coarse=rpm_coarse,
        gated_lookup=lookup,
        pedal_flag=False,
        pressure_10c5=None,
        tick=True,
    )
    for _ in range(2000):
        cycle = enrichment_step(state, inputs, hold_limit=hold)
        assert cycle.committed is not None
        stepped = enrichment_multiplier(
            m,
            committed=cycle.committed,
            gated_lookup=lookup,
            latches=cycle.state.latches,
            tick=True,
        )
        assert stepped is not None
        if (cycle.state, stepped) == (state, m):
            return m.value
        state, m = cycle.state, stepped
    raise AssertionError(f"hold {hold}: still moving after 2,000 steps")


@pytest.mark.parametrize("rpm_coarse", [40, 50, 64, 80])
def test_the_hold_limit_moves_when_never_where(rpm_coarse: int) -> None:
    """The proof ``timing_only`` cites (enrichment_state, cal 0x8794): every
    limit a byte can hold settles on the table's own value."""
    assert {_settled(hold, rpm_coarse, 154) for hold in range(256)} == {154 << 7}
    for lookup in (130, 200):
        assert {_settled(hold, rpm_coarse, lookup) for hold in (0, 25, 255)} == {lookup << 7}


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"coolant_c": 40.0}, "engine_not_warm"),
        ({"full_throttle_switch": True}, "full_throttle_switch_not_replayed"),
        ({"step_s": 0.0}, "step_not_positive"),
        ({"rpm_at": [20.0, 30.0]}, "trace_too_short"),
        ({"lookup_phi": [1.0, 1.0, float("nan"), 1.2]}, "trace_unusable"),
    ],
)
def test_a_trace_it_cannot_step_is_refused(changes: dict[str, Any], reason: str) -> None:
    with pytest.raises(EnrichmentReplayRefusalError) as refused:
        _pull(2600, 25, **changes)
    assert refused.value.reason == reason
