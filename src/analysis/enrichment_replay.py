"""How late the ECM delivers a rich request: its enrichment stage, stepped in time.

The steady simulator answers what the ECM settles on. This answers when: the
decoded request, commit and multiplier (:mod:`src.analysis.nissan_1zs44a_state_models`)
stepped at the measured rate of the enrichment timers over a trace of the
gated Fuel Targets lookup and engine speed. On stock calibrations a request
between 2,000 and 3,400 rpm without the full-throttle switch is held at 1.0 and
then ramped (about 3 s); with the hold limit at 0 (cal ``0x8794``,
ZS44A-20261225-3) it is delivered at once.

**The step is measured, not decoded**: callers pass the period of the
contract's ``ecu_enrichment_timer`` clock (``engine_sim_contract.yaml``), whose
evidence says which drives it came from.

Limits, each refused or stated rather than hidden: a warm engine only
(``coolant``), no fuel-cut hold, and the full-throttle switch as a stated
input. The result is the ECM's *command*, never delivered lambda.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from numpy.typing import ArrayLike, NDArray

from src.analysis.nissan_1zs44a_state_models import (
    BAND_HIGH,
    GATE_CLOSED,
    MULTIPLIER_ONE,
    WARM_COOLANT,
    EnrichmentInputs,
    EnrichmentLatches,
    EnrichmentState,
    MultiplierState,
    enrichment_multiplier,
    enrichment_step,
)
from src.refusal import ReasonedRefusal

#: The gate opens at a lookup of 130 (cal ``0x8B39``); below it the ECM reads 0x80.
GATE_OPEN = 130
RPM_PER_COUNT = 50.0
LOOKUP_ONE = 128


class EnrichmentReplayRefusalError(ReasonedRefusal, ValueError):
    """A trace the replay cannot step; ``reason`` names why."""


@dataclass(frozen=True)
class EnrichmentTrace:
    """The stage's output on its own clock."""

    at: NDArray[np.float64]
    #: The ECM's commanded equivalence ratio (1.0 = 14.7:1).
    phi: NDArray[np.float64]
    #: What the table asked for at the same step.
    asked: NDArray[np.float64]

    def seconds_short(self, by: float) -> float:
        """Time spent more than ``by`` leaner than the table asked."""
        if len(self.at) < 2:
            return 0.0
        return float((self.phi < self.asked - by).sum() * (self.at[1] - self.at[0]))


def _series(
    name: str, at: ArrayLike, value: ArrayLike
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    t, v = np.asarray(at, dtype=float), np.asarray(value, dtype=float)
    if t.shape != v.shape or t.ndim != 1 or len(t) < 2:
        raise EnrichmentReplayRefusalError(
            "trace_too_short", f"{name}: needs two or more paired reads"
        )
    if not (np.isfinite(t).all() and np.isfinite(v).all()) or np.any(np.diff(t) < 0):
        raise EnrichmentReplayRefusalError(
            "trace_unusable", f"{name}: times must be finite and in order, values finite"
        )
    return t, v


def replay_enrichment(
    *,
    lookup_at: ArrayLike,
    lookup_phi: ArrayLike,
    rpm_at: ArrayLike,
    rpm: ArrayLike,
    step_s: float,
    hold_limit: int,
    coolant_c: float,
    full_throttle_switch: bool,
) -> EnrichmentTrace:
    """Step the stage over a trace, from idle timers and a multiplier of 1.0.

    ``lookup_phi`` is the gated Fuel Targets lookup
    (``mem:ECM_TARGET_LOOKUP_GATED``). Reads are interpolated between their own
    times. ``hold_limit`` is cal ``0x8794`` of the tune that ran."""
    if not step_s > 0:
        raise EnrichmentReplayRefusalError("step_not_positive", f"step_s = {step_s}")
    coolant = round(coolant_c) + 50
    if coolant < WARM_COOLANT:
        raise EnrichmentReplayRefusalError(
            "engine_not_warm", f"{coolant_c} C: below 65 C the ECM takes another path (state 5)"
        )
    if full_throttle_switch:
        raise EnrichmentReplayRefusalError(
            "full_throttle_switch_not_replayed",
            "with the switch set the commit also reads 0xFFFF10C5, which is not identified",
        )
    lt, lv = _series("lookup", lookup_at, lookup_phi)
    rt, rv = _series("rpm", rpm_at, rpm)
    at = np.arange(max(lt[0], rt[0]), min(lt[-1], rt[-1]), step_s)
    if len(at) < 2:
        raise EnrichmentReplayRefusalError("trace_too_short", "lookup and rpm do not overlap")
    raw = np.clip(np.rint(np.interp(at, lt, lv) * LOOKUP_ONE), 0, 255).astype(int)
    raw = np.where(raw >= GATE_OPEN, raw, GATE_CLOSED)
    coarse = np.clip(np.interp(at, rt, rv) / RPM_PER_COUNT, 0, 255).astype(int)
    high = bool(coarse[0] >= BAND_HIGH)
    state = EnrichmentState(
        latches=EnrichmentLatches(
            warm=True, band_low=high, band_high=high, band_high_multiplier=high, above_2000=high
        ),
        commit_flag=False,
        timer_1742=0,
        timer_1744=0,
        timer_1746=0,
        timer_1748=0,
        committed=1,
    )
    multiplier = MultiplierState(MULTIPLIER_ONE, at_lookup=True)
    phi = np.empty(len(at))
    for i, (gated, speed) in enumerate(zip(raw.tolist(), coarse.tolist(), strict=True)):
        cycle = enrichment_step(
            state,
            EnrichmentInputs(
                coolant=coolant,
                rpm_coarse=speed,
                gated_lookup=gated,
                pedal_flag=False,
                pressure_10c5=None,
                tick=True,
            ),
            hold_limit=hold_limit,
        )
        assert cycle.committed is not None  # every latch and timer starts known
        state = cycle.state
        stepped = enrichment_multiplier(
            multiplier,
            committed=cycle.committed,
            gated_lookup=gated,
            latches=state.latches,
            tick=True,
        )
        assert stepped is not None  # never below 1.0, latches known
        multiplier = stepped
        phi[i] = stepped.value / MULTIPLIER_ONE
    return EnrichmentTrace(at=at, phi=phi, asked=raw / LOOKUP_ONE)


__all__ = ["EnrichmentReplayRefusalError", "EnrichmentTrace", "replay_enrichment"]
