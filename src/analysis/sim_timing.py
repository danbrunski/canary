"""Ignition timing in the paired simulator, ECU side only (E09.7).

The decoded chain from the selected timing trim to the timing byte
(:mod:`src.analysis.nissan_1zs44a_state_models`) with every unidentified term held equal
on both ROMs. It is no torque and no knock claim: those stay with E07.5's claim
refusals (:func:`ignition_timing_block` carries them as refusals). A grid
design has no logged timing, so the absolute is unknown and a change is
reported as the change if no clamp binds (``clamp_headroom_unknown``).

This was two halves in two unrelated files: the tables and the arithmetic at
one point (``paired_scenarios``, which ``run_paired`` never calls) and the
per-edit and per-design placement (``sim_cells``). They are one slice, so they
are one module:

* **At one point.** :class:`TimingState` and the image's tables
  (:class:`TimingTables`, :class:`BaseTimingImage`, read by their rom_map ids
  in :func:`timing_tables` and :func:`base_timing_image`), :func:`ignition_timing_at`
  on both ROMs, and :func:`ignition_timing_cells` over the trims' own grid.
* **Over an edit or a design.** :func:`timing_reach_reasons` (what else the
  edit reaches), :func:`ignition_timing_block` (the trims' grid, the one block
  the CLI and the ROM Editor both show) and :func:`ignition_timing_points` (every
  design point of a Monte Carlo).

``sim_cells`` re-exports the three public ``ignition_timing_*`` names and
:func:`timing_reach_reasons` for its older importers.
"""

from __future__ import annotations

import functools
import json
import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from src.analysis.ecu_application import check_image
from src.analysis.engine_dynamics import claim_refusals
from src.analysis.nissan_1zs44a_state_models import (
    CHARGE_INDEX_SHIFT,
    CHARGE_Q_DIVISOR,
    CHARGE_Q_SHIFT,
    TIMING_DELTA_CONDITIONS,
    TRIM_COLD_AT_OR_BELOW,
    TRIM_RPM_AXIS_SCALE,
    TRIM_WARM_ABOVE,
    BaseTimingCals,
    BaseTimingTables,
    SelectedTrim,
    Term279aTables,
    byte_curve8,
    byte_curve16,
    coolant_rescaled,
    rpm_byte_11ce,
    selected_timing_trim,
    timing_delta,
    timing_retard_map_3630,
    timing_term_27c6_steady,
    timing_term_1512,
    trim_lookup,
)
from src.analysis.paired_scenarios import SimKit, rpm_word
from src.analysis.paired_steady import COMPUTED_HERE, X_NOT_COMPUTED
from src.analysis.rom_effects import compare_roms
from src.analysis.rom_image import sha256_hex
from src.analysis.rom_map import RomMap
from src.analysis.sim_contract import SimulationRefusalError
from src.analysis.sim_design import SimDesign
from src.analysis.sim_montecarlo import MonteCarloResult
from src.analysis.target_phi import TwinRefusalError, resolve_table, x_from_bfs
from src.decode.ecm_lookup import BYTE_MAX

# -- the chain at one point -------------------------------------------------------------

#: The simulator's timing output, degrees BTDC (0xFFFF232E = 110 - 0xFFFF11FF).
TIMING_OUTPUT = "ignition_timing_deg"
#: The application-model output it is.
TIMING_MODEL_OUTPUT = "ignition_timing"
KnockControl = Literal["active", "fallback"]
#: The enrichment retard 0xFFFF174A (0x04C9D8) is not computed, and the change
#: moves it: phi moved (the gated Target AFR byte 0xFFFF174B and the
#: multiplier 0xFFFF26C0 feed g), or X moved (its cap 0xFFFF174C reads X)
#: where either ROM's 174B is at or above the threshold (cal 0x8792 / 0x8793
#: by the HI DET latch), the below-threshold gain (cal 0x8797 / 0x8798) is not
#: 0, or 174B is not known (:class:`EnrichmentRetardCals`).
ENRICHMENT_RETARD_UNMODELLED = "enrichment_retard_unmodelled"
#: Cal 0x8538 is not 0 on an image whose 0xFFFF27C6 must be computed:
#: 0xFFFF1512 = 0xFFFF26F2 x cal 0x8538 (0x04B96C), and 0xFFFF26F2 is
#: unidentified. 0 on every listed image, so 0xFFFF1512 = 0 there.
TERM_1512_UNMODELLED = "term_1512_unmodelled"
#: 0xFFFF279A is not provably 0 on both ROMs at the point (map 0x9B09 or curve
#: 0xCC33 reads non-zero there) and the change moves one of its inputs: BFS
#: (0xFFFF1038 feeds 0xFFFF26D0 and 0xFFFF17FA) or one of its tables. Its
#: ramps 0xFFFF1300 / 0xFFFF15E5 and 0xFFFF17FA are not computed.
TERM_279A_UNMODELLED = "term_279a_unmodelled"
#: 0xFFFF27C6's change moves across the swept 0xFFFF1B24 band
#: (:data:`CHARGE_WORD_BAND`): the timing change is a range, not a number.
CHARGE_WORD_UNRESOLVED = "charge_word_1b24_unresolved"
#: The change moves an input of 0xFFFF1B24 at the point, so 1B24 is swept on
#: each ROM independently, not held equal (:func:`charge_word_routes` names
#: which route moved it).
CHARGE_WORD_INPUTS_MOVED = "charge_word_inputs_moved"
#: 0xFFFF1B24 is a q14 equivalence-ratio-like product (0x04B98A:
#: max(0, 0xFFFF26F6 - 0xFFFF26E8) x the enrichment multiplier 0xFFFF26C0
#: >> 14; 0x4000 = 1.0), and 0xFFFF26F6 - 0xFFFF26E8 = 0x4000 +
#: 0xFFFF175C + 0xFFFF1736. 0xFFFF1736 reads X (map 0x9724) and 0xFFFF175C
#: reads BFS 0xFFFF1038 (curves 0xD34D / 0xD345); both are stateful and not
#: modelled, 0xFFFF26E8 is unidentified, and 0xFFFF26C0 follows the Target
#: AFR lookup. So 1B24 is never computed, and it changes whenever a change
#: moves X, BFS or phi while 0xFFFF175C / 0xFFFF1736 / the multiplier are
#: not neutral. It is swept over this band of 0x4000: held EQUAL on both ROMs
#: only when nothing moves it (a base-timing table edit at fixed X, BFS and
#: phi), else swept on each ROM INDEPENDENTLY (``charge_word_inputs_moved``).
#: Its only effects on 0xFFFF27C6 are the charge step b = (1B24 / 29) >> 5
#: (0xFFFF15F7) and the curve index r. The band is a stated assumption, not a
#: measured bound: 1B24 has not been read on the truck (the hypothesized
#: ``mem:ECM_TIMING_CHARGE_WORD`` awaits a live read).
CHARGE_WORD_NEUTRAL = 0x4000
CHARGE_WORD_BAND = (0.7, 1.3)
#: b steps every 29 x 32 = 928 counts of 0xFFFF1B24; r every 64.
CHARGE_STEP_COUNTS = CHARGE_Q_DIVISOR << CHARGE_Q_SHIFT
CHARGE_INDEX_STEP_COUNTS = 1 << CHARGE_INDEX_SHIFT
#: 0xFFFF26F2 is unidentified; it is multiplied by cal 0x8538, which must be 0
#: for 0xFFFF1512 to be computed (:data:`TERM_1512_UNMODELLED`), so any value
#: gives the same 0.
_UNIDENTIFIED_26F2 = 0
#: No HI DET latch / knock-control state was stated: no timing is given.
TIMING_STATE_UNSTATED = "timing_state_unstated"
#: Knock control in fallback with HI DET clear: the KS fault sets the latch on
#: every pass while its gate is open, in states 2-4 of the engine state machine
#: 0x027CC4 ([inferred] engine running) (0x04A928), so it is refused.
HIGH_DET_FORCED_BY_KS_FAULT = "high_det_forced_by_ks_fault"
#: Coolant byte = degC + 50 (DID 0x1101; 0xFFFF1079 is its cycle copy).
COOLANT_BYTE_OFFSET = 50


@dataclass(frozen=True)
class TimingState:
    """What the ignition chain reads that no run computes, stated, never
    defaulted (as the pedal flag is).

    - ``high_det``: 0xFFFF283F bit 6, the latch UpRev logs as HI DET. Warm, it
      makes 0xFFFF1777 read trim B (else A).
    - ``knock_control``: ``fallback`` is 0xFFFF479D bit 7 (retard target
      0xFFFF13FE = cal 0x821F << 8 = 0xFB00, -5 deg).

    Fallback with HI DET clear is refused (``high_det_forced_by_ks_fault``):
    the latch logic runs while its gate is open (0xFFFF2876 bit 6, set by the
    knock task on its first pass, and 0xFFFF4782 bit 5 clear), and inside it
    0x04A928-0x04A990 sets bit 6 on every pass while 0xFFFF479D bit 7 (the KS
    fault) is set. 0xFFFF4782 is the cycle copy of 0xFFFF4783, written only
    by the engine state machine 0x027CC4: bit 5 set in state 1 (the run-down
    after a stop), clear in states 2-4 (0xFFFF282A bit 5, the VTC and KS
    diagnosis enable: the engine running or starting [inferred meaning, the
    structure is read from the listing]). So with the engine running the
    fallback forces HI DET; outside the gate 0x04A956-0x04A96E writes bit 6 =
    cal 0x86DE bit 7 (0 on the listed images), which is not a running steady
    state. HI DET set with knock control active, and both clear, stay
    reachable (the latch holds after the fault clears). The knock retard
    itself is a held term; the trim-difference branch (0x04A512) fires on
    one cycle and is not a steady state."""

    high_det: bool
    knock_control: KnockControl
    source: str

    def __post_init__(self) -> None:
        if self.knock_control not in ("active", "fallback"):
            raise SimulationRefusalError(
                "knock_control_invalid", f"{self.knock_control!r} is not active or fallback"
            )
        if not self.source.strip():
            raise SimulationRefusalError("timing_state_unsourced", "say where the state comes from")
        if self.knock_control == "fallback" and not self.high_det:
            raise SimulationRefusalError(
                HIGH_DET_FORCED_BY_KS_FAULT,
                "knock control in fallback (0xFFFF479D bit 7, the KS fault) sets HI DET on every "
                "pass of the latch logic (0x04A928-0x04A990) while its gate is open, and the "
                "gate is open in states 2-4 of the engine state machine 0x027CC4 (0xFFFF4782 "
                "bit 5 clear; [inferred] engine running), with cal 0x8ADC bit 7 set (pinned): "
                "fallback with HI DET clear is not a running steady state. State high_det set "
                "with fallback",
            )


@dataclass(frozen=True)
class EnrichmentRetardCals:
    """The calibration bytes that decide whether the enrichment retard
    0xFFFF174A = max(0, min(0xFFFF174C, g)) (0x04C9D8) can be nonzero, by
    rom_map id. 0xFFFF174C reads X ((X - 0xFFFF174D) x 0xFFFF174E /
    (0x80 - 0xFFFF174D), capped at 174E), so an X move changes it wherever g
    is not 0. g is 0 below the threshold only when the below-threshold gain
    is 0: there it is ((0xFFFF174B << 7) - 0xFFFF26C0) x that gain. The HI
    DET latch picks the pair (0x04C9EE)."""

    #: Cal 0x8792 / 0x8793 (``enrichment_retard_threshold`` / ``_high_det``).
    threshold_clear: int
    threshold_set: int
    #: Cal 0x8797 / 0x8798 (``enrichment_retard_below_gain`` / ``_high_det``).
    below_gain_clear: int
    below_gain_set: int

    def may_retard(self, lookup_byte: int | None, *, high_det: bool) -> bool:
        """Whether 0xFFFF174A may be nonzero at this gated Target AFR byte
        0xFFFF174B (``None``: not known at the point, so it may)."""
        threshold, gain = (
            (self.threshold_set, self.below_gain_set)
            if high_det
            else (self.threshold_clear, self.below_gain_clear)
        )
        return lookup_byte is None or gain != 0 or lookup_byte >= threshold


@dataclass(frozen=True)
class BaseTimingImage:
    """One image's 0xFFFF27C6 chain tables and calibration bytes, the tables
    of 0xFFFF279A's inputs and the enrichment retard's thresholds, each read
    by its rom_map id (:func:`base_timing_image`)."""

    tables: BaseTimingTables
    cals: BaseTimingCals
    #: Cal 0x8538 (rom_map ``base_timing_1512_gain``).
    cal_8538: int
    retard: Term279aTables
    enrichment: EnrichmentRetardCals


@dataclass(frozen=True)
class TimingTables:
    """One image's timing trims (map ``slot``) and their axes, raw bytes, and
    the base-sum terms' tables (:class:`BaseTimingImage`)."""

    a: tuple[tuple[int, ...], ...]
    b: tuple[tuple[int, ...], ...]
    rpm_axis: tuple[int, ...]
    load_axis: tuple[int, ...]
    base_term: BaseTimingImage


def _raw_rows(
    image: bytes, rom_map: RomMap, table_id: str, slot: int | None
) -> list[tuple[int, ...]]:
    table = rom_map.table(table_id)
    if table.dtype != "u8":
        raise SimulationRefusalError("timing_table_dtype", f"{table_id} is {table.dtype}, not u8")
    start = rom_map.table_address(table, slot if table.slot_offset is not None else None)
    return [
        tuple(image[start + r * table.cols : start + (r + 1) * table.cols])
        for r in range(table.rows)
    ]


#: The rom_map ids of the 0xFFFF27C6 chain's tables and calibration bytes
#: (:class:`BaseTimingTables`, :class:`BaseTimingCals`, cal 0x8538) and of
#: 0xFFFF279A's input tables (:class:`Term279aTables`); their axes come from
#: the map (:func:`base_timing_rom_ids`).
BASE_TIMING_TABLE_IDS: tuple[str, ...] = (
    "base_timing_rate_map",
    "base_timing_charge_map",
    "base_timing_load_curve",
    "base_timing_coolant_curve",
    "base_timing_charge_curve",
    "base_timing_rate_coolant_curve",
    "base_timing_rate_charge_curve",
    "base_timing_time_gain",
    "base_timing_rate_rpm_gain",
    "base_timing_rate_factor_gain",
    "base_timing_time_offset",
    "base_timing_1512_gain",
)
TERM_279A_TABLE_IDS: tuple[str, ...] = (
    "timing_retard_26d9_map",
    "timing_retard_26d0_rpm_curve",
    "timing_retard_26d0_bfs_curve",
    "timing_retard_26d0_coolant_curve",
    "timing_retard_17fa_rpm_curve",
    "timing_retard_17fa_bfs_curve",
)


def base_timing_rom_ids(rom_map: RomMap) -> frozenset[str]:
    """Every rom_map id :func:`base_timing_image` reads, axes included: the
    tables whose change the timing computation itself accounts for."""
    ids = set(BASE_TIMING_TABLE_IDS) | set(TERM_279A_TABLE_IDS)
    for table_id in list(ids):
        axes = rom_map.table(table_id).axes
        ids |= {a for a in (axes.rows, axes.cols) if a is not None}
    return frozenset(ids)


def _flat(image: bytes, rom_map: RomMap, table_id: str) -> tuple[int, ...]:
    return tuple(v for row in _raw_rows(image, rom_map, table_id, None) for v in row)


def _cal(image: bytes, rom_map: RomMap, table_id: str) -> int:
    (value,) = _flat(image, rom_map, table_id)
    return value


def _axes(rom_map: RomMap, table_id: str) -> tuple[str, str]:
    axes = rom_map.table(table_id).axes
    if axes.rows is None or axes.cols is None:
        raise SimulationRefusalError("timing_axes_unmapped", f"{table_id}'s axes are not mapped")
    return axes.rows, axes.cols


def base_timing_image(image: bytes, rom_map: RomMap) -> BaseTimingImage:
    """The 0xFFFF27C6 chain's and 0xFFFF279A's tables and calibration bytes
    from ``image``, each by its rom_map id, never by a copied offset."""
    rows, cols = _axes(rom_map, "base_timing_rate_map")
    if _axes(rom_map, "base_timing_charge_map") != (rows, cols):
        raise SimulationRefusalError(
            "timing_axes_unmapped", "0x9B89 and 0x9AF9 do not share their axes in the map"
        )
    r_rows, r_cols = _axes(rom_map, "timing_retard_26d9_map")
    return BaseTimingImage(
        tables=BaseTimingTables(
            rate_map_9af9=tuple(_raw_rows(image, rom_map, "base_timing_rate_map", None)),
            charge_map_9b89=tuple(_raw_rows(image, rom_map, "base_timing_charge_map", None)),
            rpm_axis_c890=_flat(image, rom_map, rows),
            load_axis_c88c=_flat(image, rom_map, cols),
            load_curve_cd9b=_flat(image, rom_map, "base_timing_load_curve"),
            coolant_curve_cebb=_flat(image, rom_map, "base_timing_coolant_curve"),
            charge_curve_ceab=_flat(image, rom_map, "base_timing_charge_curve"),
            coolant_curve_d9af=_flat(image, rom_map, "base_timing_rate_coolant_curve"),
            charge_curve_d60f=_flat(image, rom_map, "base_timing_rate_charge_curve"),
        ),
        cals=BaseTimingCals(
            cal_880d=_cal(image, rom_map, "base_timing_time_gain"),
            cal_880e=_cal(image, rom_map, "base_timing_rate_rpm_gain"),
            cal_8440=_cal(image, rom_map, "base_timing_rate_factor_gain"),
            cal_8b0c=_cal(image, rom_map, "base_timing_time_offset"),
        ),
        cal_8538=_cal(image, rom_map, "base_timing_1512_gain"),
        retard=Term279aTables(
            map_9b09=tuple(_raw_rows(image, rom_map, "timing_retard_26d9_map", None)),
            rpm_axis_c8fc=_flat(image, rom_map, r_rows),
            coolant_axis_c904=_flat(image, rom_map, r_cols),
            curve_cc1b=_flat(image, rom_map, "timing_retard_26d0_rpm_curve"),
            curve_cc2b=_flat(image, rom_map, "timing_retard_26d0_bfs_curve"),
            curve_cc33=_flat(image, rom_map, "timing_retard_26d0_coolant_curve"),
            curve_d335=_flat(image, rom_map, "timing_retard_17fa_rpm_curve"),
            curve_d33d=_flat(image, rom_map, "timing_retard_17fa_bfs_curve"),
        ),
        enrichment=EnrichmentRetardCals(
            threshold_clear=_cal(image, rom_map, "enrichment_retard_threshold"),
            threshold_set=_cal(image, rom_map, "enrichment_retard_threshold_high_det"),
            below_gain_clear=_cal(image, rom_map, "enrichment_retard_below_gain"),
            below_gain_set=_cal(image, rom_map, "enrichment_retard_below_gain_high_det"),
        ),
    )


def timing_tables(image: bytes, rom_map: RomMap, *, slot: int) -> TimingTables:
    """The trims the ECM reads in map ``slot`` (rom map kinds ``timing_trim_a``
    / ``timing_trim_b``) and their axes, from the map, never from a copy of
    their offsets, with the base-sum terms' tables (:func:`base_timing_image`)."""

    def placed(kind: str) -> str:
        found = [t.id for t in rom_map.tables if t.kind == kind and slot in rom_map.table_slots(t)]
        if len(found) != 1:
            raise SimulationRefusalError(
                "timing_table_unmapped", f"{kind} in map {slot}: {found or 'none'}"
            )
        return found[0]

    a_id, b_id = placed("timing_trim_a"), placed("timing_trim_b")
    axes = rom_map.table(a_id).axes
    if axes.rows is None or axes.cols is None or rom_map.table(b_id).axes != axes:
        raise SimulationRefusalError("timing_axes_unmapped", "the trims' axes are not both mapped")
    (rpm_axis,) = zip(*_raw_rows(image, rom_map, axes.rows, None), strict=True)
    (load_axis,) = _raw_rows(image, rom_map, axes.cols, None)
    return TimingTables(
        a=tuple(_raw_rows(image, rom_map, a_id, slot)),
        b=tuple(_raw_rows(image, rom_map, b_id, slot)),
        rpm_axis=tuple(rpm_axis),
        load_axis=tuple(load_axis),
        base_term=base_timing_image(image, rom_map),
    )


def coolant_byte(coolant_c: float) -> int:
    """The ECM's coolant byte for a stated temperature (degC + 50, 0..255)."""
    return max(0, min(BYTE_MAX, round(coolant_c) + COOLANT_BYTE_OFFSET))


def coolant_rescaled_byte(coolant_c: float) -> int:
    """The ECM's RESCALED coolant byte 0xFFFF1077 for a stated temperature:
    :func:`coolant_byte` (0xFFFF1083, degC + 50) through the firmware's
    rescale ``0x03A1F0`` (:func:`coolant_rescaled`; degC = byte x 0.625 -
    40, 90 degC is 208). The base timing term reads this byte, the trim
    selection the degC + 50 one: never pass one for the other."""
    return coolant_rescaled(coolant_byte(coolant_c))


def _selection(
    t: TimingTables, state: TimingState, rpm_word: int, x: int, coolant: int, pedal: bool
) -> SelectedTrim:
    return selected_timing_trim(
        table_a=t.a,
        table_b=t.b,
        rpm_axis=t.rpm_axis,
        load_axis=t.load_axis,
        rpm_word=rpm_word,
        load_byte=x,
        coolant=coolant,
        pedal_flag=pedal,
        high_det=state.high_det,
    )


def _table_read(state: TimingState, coolant: int) -> Literal["a", "b"] | None:
    """Which trim 0xFFFF1777 reads: ``None`` in the blend band."""
    if coolant <= TRIM_COLD_AT_OR_BELOW:
        return "a"
    if coolant <= TRIM_WARM_ABOVE:
        return None
    return "b" if state.high_det else "a"


# The reason `_unread_changes` names, and the only one `timing_cell_summary` counts as
# "a changed trim the ECM does not read". A prefix match on "trim_" also caught
# `trim_term_floor_may_bind` (a trim the ECM DOES read, below the term's floor), which
# counted a read cell as an edit that changes nothing.
_TRIM_NOT_READ = re.compile(r"trim_[ab]_not_read:")


def _unread_changes(
    base: TimingTables,
    cand: TimingTables,
    state: TimingState,
    *,
    rpm_word: int,
    load: int,
    coolant: int,
) -> list[str]:
    """A trim the edit changed at this point that the selection does not read:
    named, so a zero change is never silent about an edit. Both images' table
    is read at the candidate's coordinates, so an X move alone (a K edit) is
    not mistaken for an edit to the table."""
    read = _table_read(state, coolant)
    out = []
    for name in ("a", "b"):
        if read is None or read == name:
            continue
        before = trim_lookup(getattr(base, name), base.rpm_axis, base.load_axis, rpm_word, load)
        after = trim_lookup(getattr(cand, name), cand.rpm_axis, cand.load_axis, rpm_word, load)
        if before.trim != after.trim:
            why = (
                "coolant_at_or_below_56c"
                if coolant <= TRIM_COLD_AT_OR_BELOW
                else ("high_det_latch_set" if state.high_det else "high_det_latch_clear")
            )
            out.append(f"trim_{name}_not_read:{why}")
    return out


def _charge_band() -> tuple[int, int]:
    lo, hi = CHARGE_WORD_BAND
    return math.ceil(CHARGE_WORD_NEUTRAL * lo), math.floor(CHARGE_WORD_NEUTRAL * hi)


def _charge_index(w1b24: int) -> int:
    """``r`` of 0x04BA6C over the band (inside 0x2000..0x6000)."""
    return (w1b24 - 0x2000) >> CHARGE_INDEX_SHIFT


def charge_word_sweep(*images: BaseTimingTables) -> tuple[int, ...]:
    """The 0xFFFF1B24 values that give every distinct 0xFFFF27C6 over
    :data:`CHARGE_WORD_BAND`: both ends and every step of b (every
    :data:`CHARGE_STEP_COUNTS`), and every step of the curve index r too
    unless both r-indexed curves (0xCEAB, 0xD60F) read one value across the
    band on every image. 27C6 reads 1B24 only through b and r, so between two
    consecutive values here it is constant: no step is missed."""
    lo, hi = _charge_band()
    values = {lo, hi}
    step = CHARGE_STEP_COUNTS
    values |= set(range(lo - lo % step + step, hi + 1, step))
    indices = range(_charge_index(lo), _charge_index(hi) + 1)
    flat = all(
        len({byte_curve8(curve, r) for r in indices}) == 1
        for tables in images
        for curve in (tables.charge_curve_ceab, tables.charge_curve_d60f)
    )
    if not flat:
        index_step = CHARGE_INDEX_STEP_COUNTS
        values |= set(range(lo - lo % index_step + index_step, hi + 1, index_step))
    return tuple(sorted(values))


@functools.lru_cache(maxsize=1 << 16)
def _term_27c6(
    rpm_word: int, x: int, coolant: int, w1b24: int, tables: BaseTimingTables, cals: BaseTimingCals
) -> int:
    return timing_term_27c6_steady(
        rpm_word=rpm_word,
        x=x,
        coolant_1077=coolant,
        w1b24=w1b24,
        w1512=timing_term_1512(_UNIDENTIFIED_26F2, 0),
        tables=tables,
        cals=cals,
    ).term


def _279a_zero(retard: Term279aTables, *, rpm_word: int, coolant: int) -> bool:
    """0xFFFF279A is 0 at the point: 0xFFFF26D9 = 0xFFFF3630 x ramp >> 8 is 0
    when map 0x9B09 reads 0 there, 0xFFFF26D0 (a product with curve 0xCC33's
    byte) is 0 when 0xCC33 reads 0, and 0xFFFF17FA only subtracts before the
    clamp at 0 (0x04C952)."""
    b3630 = timing_retard_map_3630(
        retard.map_9b09,
        retard.rpm_axis_c8fc,
        retard.coolant_axis_c904,
        rpm_byte_11ce(rpm_word),
        coolant,
    )
    return b3630 == 0 and byte_curve16(retard.curve_cc33, coolant) == 0


@dataclass(frozen=True)
class _BaseSumChange:
    """The base-sum terms the chain computes beside the trim term."""

    #: 0xFFFF27C6's change ``(min, max)`` over the 1B24 sweep; ``None`` when
    #: it cannot be computed (``reasons``).
    term_27c6: tuple[int, int] | None
    #: ``zero`` (0 on both ROMs), ``held_equal`` or ``unmodelled``.
    term_279a: str
    reasons: tuple[str, ...]
    #: The routes that moved 0xFFFF1B24 (:func:`charge_word_routes`); empty
    #: when it is held equal on both ROMs.
    charge_word_routes: tuple[str, ...] = ()


def charge_word_routes(*, x_moved: bool, bfs_moved: bool, phi_moved: bool) -> tuple[str, ...]:
    """Which of 0xFFFF1B24's inputs a change moves at a point: 0xFFFF1736
    reads X (map 0x9724), 0xFFFF175C reads BFS 0xFFFF1038 (curves 0xD34D /
    0xD345), and the enrichment multiplier 0xFFFF26C0 follows the Target AFR
    lookup (phi)."""
    routes = []
    if x_moved:
        routes.append("0xFFFF1736 via X")
    if bfs_moved:
        routes.append("0xFFFF175C via BFS")
    if phi_moved:
        routes.append("0xFFFF26C0 via the Target AFR lookup")
    return tuple(routes)


def _base_sum_change(
    base: BaseTimingImage,
    candidate: BaseTimingImage,
    *,
    rpm_word: int,
    x_base: int,
    x_candidate: int,
    coolant: int,
    bfs_moved: bool,
    phi_moved: bool,
) -> _BaseSumChange:
    reasons: list[str] = []
    routes = charge_word_routes(
        x_moved=x_base != x_candidate, bfs_moved=bfs_moved, phi_moved=phi_moved
    )
    if all(_279a_zero(i.retard, rpm_word=rpm_word, coolant=coolant) for i in (base, candidate)):
        term_279a = "zero"
    elif bfs_moved or base.retard != candidate.retard:
        term_279a = "unmodelled"
        reasons.append(TERM_279A_UNMODELLED)
    else:
        term_279a = "held_equal"
    moves = bool(routes) or (base.tables, base.cals, base.cal_8538) != (
        candidate.tables,
        candidate.cals,
        candidate.cal_8538,
    )
    if not moves:
        return _BaseSumChange((0, 0), term_279a, tuple(reasons))
    if base.cal_8538 or candidate.cal_8538:
        return _BaseSumChange(None, term_279a, (TERM_1512_UNMODELLED, *reasons), routes)
    sweep = charge_word_sweep(base.tables, candidate.tables)
    if routes:
        # 1B24 differs between the ROMs by an unknown amount: each ROM takes
        # any value in the band, independently (every pair of steps).
        on_base = [_term_27c6(rpm_word, x_base, coolant, a, base.tables, base.cals) for a in sweep]
        on_candidate = [
            _term_27c6(rpm_word, x_candidate, coolant, a, candidate.tables, candidate.cals)
            for a in sweep
        ]
        span = (min(on_candidate) - max(on_base), max(on_candidate) - min(on_base))
        return _BaseSumChange(span, term_279a, tuple(reasons), routes)
    deltas = [
        _term_27c6(rpm_word, x_candidate, coolant, a, candidate.tables, candidate.cals)
        - _term_27c6(rpm_word, x_base, coolant, a, base.tables, base.cals)
        for a in sweep
    ]
    return _BaseSumChange((min(deltas), max(deltas)), term_279a, tuple(reasons))


def ignition_timing_at(
    base: TimingTables,
    candidate: TimingTables,
    state: TimingState | None,
    *,
    rpm_word: int,
    x_base: int,
    x_candidate: int,
    coolant_c: float,
    pedal_flag: bool,
    phi_moved: bool,
    bfs_moved: bool,
    lookup_bytes: tuple[int | None, int | None] | None = None,
    base_timing_deg: int | None = None,
) -> dict[str, Any]:
    """Both ROMs' ignition timing at one point (``ignition_timing_deg``):
    base, candidate, change, status and reasons
    (:func:`~src.analysis.nissan_1zs44a_state_models.timing_delta`). ``x_base`` /
    ``x_candidate`` are each ROM's own X (a K or Fuel Comp change moves it);
    ``bfs_moved`` says whether each ROM's own BFS word differs (0xFFFF279A's
    inputs read BFS, not X); ``lookup_bytes`` is each ROM's gated Target AFR
    byte 0xFFFF174B at the point (``None``, or a ``None`` byte: not known, so
    an X move may move the enrichment retard 0xFFFF174A, held
    ``enrichment_retard_unmodelled``); ``base_timing_deg`` is the base's
    logged timing where the design has it.

    0xFFFF27C6 is computed per ROM (:func:`timing_term_27c6_steady` on that
    ROM's tables at its own X, the rescaled coolant byte, the same rpm word)
    with 0xFFFF1B24 swept over :data:`CHARGE_WORD_BAND`: held equal on both
    ROMs when the change moves none of its inputs, else swept on each ROM
    independently (``charge_word_inputs_moved``, the routes in
    ``charge_word_routes``: X, BFS or phi move it). An answer that moves
    across the band is status ``range`` with ``delta_min`` / ``delta_max``
    (``charge_word_1b24_unresolved``).
    0xFFFF279A is 0 where its maps read 0 on both ROMs, else held equal unless
    the change moves its inputs (``term_279a_unmodelled``)."""
    out: dict[str, Any] = {
        "base": None,
        "candidate": None,
        "delta": None,
        "delta_min": None,
        "delta_max": None,
        "candidate_min": None,
        "candidate_max": None,
        "trim_term_delta": None,
        "term_27c6_delta": None,
        "term_279a": None,
        "charge_word_routes": None,
        "status": "unevaluable",
        "reasons": [TIMING_STATE_UNSTATED],
        "table_read": None,
    }
    if state is None:
        return out
    coolant = coolant_byte(coolant_c)
    sel_b = _selection(base, state, rpm_word, x_base, coolant, pedal_flag)
    sel_c = _selection(candidate, state, rpm_word, x_candidate, coolant, pedal_flag)
    terms = _base_sum_change(
        base.base_term,
        candidate.base_term,
        rpm_word=rpm_word,
        x_base=x_base,
        x_candidate=x_candidate,
        coolant=coolant_rescaled_byte(coolant_c),
        bfs_moved=bfs_moved,
        phi_moved=phi_moved,
    )
    # 0xFFFF174A moves with phi, and with X wherever g is not ruled 0 on
    # either ROM: its cap 0xFFFF174C reads X. An unknown byte may retard.
    known = lookup_bytes if lookup_bytes is not None else (None, None)
    retard_moves = phi_moved or (
        x_base != x_candidate
        and any(
            image.enrichment.may_retard(byte, high_det=state.high_det)
            for image, byte in zip((base.base_term, candidate.base_term), known, strict=True)
        )
    )
    held = [ENRICHMENT_RETARD_UNMODELLED] if retard_moves else []
    held += terms.reasons
    d = timing_delta(
        sel_b.selected,
        sel_c.selected,
        base_timing_deg=base_timing_deg,
        held_reasons=held,
        other_delta=terms.term_27c6 if terms.term_27c6 is not None else (0, 0),
    )
    unread = _unread_changes(
        base,
        candidate,
        state,
        rpm_word=rpm_word,
        load=BYTE_MAX if pedal_flag else x_candidate,
        coolant=coolant,
    )
    ranged = [CHARGE_WORD_UNRESOLVED] if d.status == "range" else []
    if terms.charge_word_routes:
        ranged.append(CHARGE_WORD_INPUTS_MOVED)
    out.update(
        base=d.base_deg,
        candidate=d.candidate_deg,
        delta=d.delta_deg,
        delta_min=d.delta_min_deg,
        delta_max=d.delta_max_deg,
        candidate_min=d.candidate_min_deg,
        candidate_max=d.candidate_max_deg,
        trim_term_delta=d.trim_term_delta,
        term_27c6_delta=None if terms.term_27c6 is None else list(terms.term_27c6),
        term_279a=terms.term_279a,
        charge_word_routes=list(terms.charge_word_routes),
        status=d.status,
        reasons=[*d.reasons, *ranged, *unread],
        table_read=_table_read(state, coolant),
    )
    return out


def ignition_timing_cells(
    base: TimingTables,
    candidate: TimingTables,
    state: TimingState,
    *,
    coolant_c: float,
    pedal_flag: bool = False,
) -> list[dict[str, Any]]:
    """:func:`ignition_timing_at` at every node of the trims' own grid (rpm
    word = axis byte x 4, X = the load axis byte, the same X and BFS on both
    ROMs): one row per trim cell, so a trim edit shows in exactly the cells it
    changed, and an edit to the 0xFFFF27C6 tables in the cells whose rpm and
    X read the edited cells. X is the grid's coordinate here, not computed
    from a ROM, which is why an edit that moves X needs the per-point result
    instead."""
    rows = []
    for r, rpm_byte in enumerate(base.rpm_axis):
        for c, load in enumerate(base.load_axis):
            at = ignition_timing_at(
                base,
                candidate,
                state,
                rpm_word=rpm_byte * TRIM_RPM_AXIS_SCALE,
                x_base=load,
                x_candidate=load,
                coolant_c=coolant_c,
                pedal_flag=pedal_flag,
                phi_moved=False,
                bfs_moved=False,
            )
            rows.append(
                {"row": r, "col": c, "rpm_word": rpm_byte * TRIM_RPM_AXIS_SCALE, "x": load, **at}
            )
    return rows


def timing_cell_summary(cells: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Counts by kind of answer, and the cells where timing changes (a range
    that is not exactly 0 counts) or a changed trim is not read."""
    ranged = [c for c in cells if c["status"] == "range"]
    changed = [c for c in cells if c["delta"] not in (None, 0) or c["status"] == "range"]
    unread = [c for c in cells if any(_TRIM_NOT_READ.match(r) for r in c["reasons"])]
    unevaluable = [c for c in cells if c["status"] == "unevaluable"]
    return {
        "cells": len(cells),
        "changed": len(changed),
        "ranged": len(ranged),
        "unevaluable": len(unevaluable),
        "changed_trim_not_read": len(unread),
        "reasons": sorted({r for c in cells for r in c["reasons"]}),
    }


# -- an edit's timing reach, and the design's points ------------------------------------


def _load_point_scaler(kit: SimKit, image: bytes, *, slot: int) -> int:
    try:
        table = resolve_table(
            image,
            kit.rom_map,
            kit.twin,
            viewer=kit.viewer,
            application_model=(kit.model, kit.model_sha256),
            expected_sha256=sha256_hex(image),
            slot=slot,
        )
    except TwinRefusalError as exc:
        raise SimulationRefusalError(f"target_table:{exc.reason}", str(exc)) from exc
    if table.load_point_scaler is None:
        raise SimulationRefusalError(
            "load_point_scaler_unresolved", "an image's Load Point Scaler was not read"
        )
    return int(table.load_point_scaler)


def _torque_and_knock(kit: SimKit) -> dict[str, Any]:
    """What a timing change says about torque and knock: E07.5's own refusals
    (no subsystem standing is supplied, so none is validated), never a claim."""
    rollout = next(m.id for m in kit.contract.modes if m.kind == "coupled_rollout")
    torque = claim_refusals(kit.contract, {}, rollout, "torque", changed_controls=["spark"])
    knock = claim_refusals(kit.contract, {}, rollout, "knock", changed_controls=["spark"])
    spark = [r for r in torque if r.startswith("spark_response_unmeasured")]
    return {
        "torque": {
            "status": "unsupported" if torque else "supported",
            # The refusal about the change itself, before the standing ones.
            "reason": next(iter(spark or torque), None),
            "reasons": torque,
        },
        "knock": {"status": "unsupported" if knock else "supported", "reasons": knock},
    }


#: A changed byte other than the timing trims reaches ``ignition_timing``
#: (``compare_roms``): suffixed with the node it changes. The trims' own grid
#: holds every other term equal, so such an edit gives no timing there.
TIMING_INPUT_CHANGED = "timing_input_changed"
#: ``compare_roms`` provenance for the timing reach: the caller's map slot.
_TIMING_SLOT_SOURCE = "timing_block_caller_slot"


def timing_reach_reasons(
    kit: SimKit, base_image: bytes, candidate_image: bytes, *, slot: int
) -> list[str]:
    """Why ``ignition_timing_deg`` cannot be given for this edit beyond what
    the timing computation reads itself: every changed byte outside the two
    timing trims and the base-sum terms' tables
    (:func:`base_timing_rom_ids`: the 0xFFFF27C6
    chain and 0xFFFF279A's inputs, computed or refused per point) is traced
    with :func:`~src.analysis.rom_effects.compare_roms`, and one that reaches
    the ``ignition_timing`` output names its node
    (``timing_input_changed:<node>``); a byte no node reads is
    ``unknown_bytes_changed``, since nothing says it cannot. Checksum words and
    inactive slot copies reach nothing. Empty when only those tables (or
    nothing) changed."""
    report = compare_roms(
        base_image,
        candidate_image,
        kit.rom_map,
        kit.model,
        kit.model_sha256,
        base_slot=slot,
        candidate_slot=slot,
        slot_source=_TIMING_SLOT_SOURCE,
    )
    if report.outcome == "identical":
        return []
    if report.reason is not None:
        return [f"effects_unevaluable:{report.reason}"]
    trims = {t.id for t in kit.rom_map.tables if t.kind in ("timing_trim_a", "timing_trim_b")}
    trims |= base_timing_rom_ids(kit.rom_map)
    path = set(report.output(TIMING_MODEL_OUTPUT).path)
    reasons: list[str] = []
    for r in report.ranges:
        if r.byte_class in ("checksum", "inactive_for_scenario"):
            continue
        if r.byte_class in ("unknown", "mapped_unmodelled"):
            reasons.append("unknown_bytes_changed")
            continue
        if {w.split(" (slot ", 1)[0] for w in r.what} <= trims:
            continue
        reasons += [f"{TIMING_INPUT_CHANGED}:{n}" for n in r.nodes if n in path]
    return list(dict.fromkeys(reasons))


def _carried_by_points(kit: SimKit, node: str) -> bool:
    """Whether a changed node reaches ``ignition_timing`` only through what
    :func:`ignition_timing_points` computes per ROM: the contract quantities
    the slice computes (``COMPUTED_HERE``: BFS, and X from it through each
    ROM's Load Point Scaler). Such a change (K, Fuel Comp, the scaler) is in
    each ROM's own X and BFS. The points compute the trims and 0xFFFF27C6 from
    those, but not everything downstream of them: the charge word 0xFFFF1B24
    reads X (through 0xFFFF1736) and BFS (through 0xFFFF175C), neither
    modelled, so :func:`ignition_timing_at` sweeps it on each ROM
    independently and names ``charge_word_inputs_moved``; 0xFFFF279A reads BFS
    and is ``term_279a_unmodelled`` unless provably 0. That is why dropping
    ``timing_input_changed`` for such a node is sound: its unmodelled routes
    are named per pair instead. Any other route to the timing writer is still
    named."""
    computed = {n for n, q in kit.contract.by_manifest_node().items() if q.id in COMPUTED_HERE}
    if node in computed:
        return True
    children: dict[str, set[str]] = {}
    for n in kit.model.nodes:
        for dep in n.depends_on:
            children.setdefault(dep, set()).add(n.id)
    writer = kit.model.output(TIMING_MODEL_OUTPUT).written_by
    seen, todo = {node}, [node]
    while todo:
        for child in children.get(todo.pop(), ()):
            if child == writer:
                return False
            if child not in seen and child not in computed:
                seen.add(child)
                todo.append(child)
    return True


def ignition_timing_block(
    kit: SimKit,
    base_image: bytes,
    candidate_image: bytes,
    state: TimingState | None,
    *,
    slot: int,
    coolant_c: float | None,
    all_cells: bool,
) -> dict[str, Any]:
    """``ignition_timing_deg`` on the trims' own grid (E09.7), the one block
    the CLI and the ROM Editor both show. An edit that changes a trim refuses
    without a stated timing state (``timing_state_unstated``): which trim the
    ECM reads warm is 0xFFFF283F bit 6, which nothing reads, so there is no
    default. An edit with any other change that reaches ``ignition_timing``
    (:func:`timing_reach_reasons`) is ``unevaluable`` with those reasons and
    no cells: the trims' grid holds that change's terms equal, so its "0
    changed" would be a claim the chain cannot make. ``all_cells`` False keeps
    the cells that change or name a reason beyond ``clamp_headroom_unknown``."""
    check_image(base_image, kit.model)
    check_image(candidate_image, kit.model)
    base_t = timing_tables(base_image, kit.rom_map, slot=slot)
    cand_t = timing_tables(candidate_image, kit.rom_map, slot=slot)
    trims = (base_t.a, base_t.b) != (cand_t.a, cand_t.b)
    base_terms = base_t.base_term != cand_t.base_term
    edited = trims or base_terms
    reach = timing_reach_reasons(kit, base_image, candidate_image, slot=slot)
    block: dict[str, Any] = {
        "output": TIMING_OUTPUT,
        "model_output": TIMING_MODEL_OUTPUT,
        "units": "deg_btdc",
        "side": "ecu: the timing byte's chain, no plant",
        "trims_changed": trims,
        "base_timing_tables_changed": base_terms,
        "other_inputs_changed": reach,
        "conditions": list(TIMING_DELTA_CONDITIONS),
        **_torque_and_knock(kit),
    }
    if state is None:
        if edited:
            raise SimulationRefusalError(
                TIMING_STATE_UNSTATED,
                "the edit changes a timing trim or a base timing table: state the HI DET latch "
                "(set|clear) and knock control (active|fallback); nothing reads 0xFFFF283F bit 6, "
                "so there is no default",
            )
        return {**block, "status": "unevaluable", "reasons": [TIMING_STATE_UNSTATED, *reach]}
    if coolant_c is None:
        raise SimulationRefusalError(
            "timing_coolant_unstated", "the timing cells need a stated coolant temperature"
        )
    stated = {
        "high_det": state.high_det,
        "knock_control": state.knock_control,
        "source": state.source,
    }
    if reach:
        return {**block, "status": "unevaluable", "reasons": reach, "state": stated}
    cells = ignition_timing_cells(base_t, cand_t, state, coolant_c=coolant_c)
    quiet = {"clamp_headroom_unknown"}
    shown = [c for c in cells if c["delta"] not in (None, 0) or set(c["reasons"]) - quiet]
    return {
        **block,
        "status": "evaluated",
        "state": stated,
        "cells_at": {
            "coolant_c": coolant_c,
            "pedal_flag": False,
            "grid": "the trims' own nodes: rpm word = axis byte x 4, X = load axis byte",
        },
        "summary": timing_cell_summary(cells),
        "cells": cells if all_cells else shown,
    }


def _lookup_byte(kit: SimKit, phi: float) -> int | None:
    """The gated Target AFR byte 0xFFFF174B behind a twin phi: phi is
    ``(174B << cell_to_word_shift) / 2**q_bits``. ``None`` when phi is not
    known (the gate's hysteresis band) or is not a whole byte."""
    if not math.isfinite(phi):
        return None
    scale = 1 << (kit.twin.reference.q_bits - kit.twin.table.cell_to_word_shift)
    byte = phi * scale
    return int(byte) if byte.is_integer() and 0 <= byte <= 0xFF else None


#: What each design-point outcome carries from :func:`ignition_timing_at`.
_POINT_KEYS: tuple[str, ...] = (
    "status",
    "delta",
    "delta_min",
    "delta_max",
    "trim_term_delta",
    "term_27c6_delta",
    "term_279a",
    "charge_word_routes",
    "reasons",
)


def ignition_timing_points(
    kit: SimKit,
    result: MonteCarloResult,
    design: SimDesign,
    base_image: bytes,
    candidate_image: bytes,
    state: TimingState | None,
    *,
    slot: int,
) -> list[dict[str, Any]]:
    """``ignition_timing_deg`` at every design point (E09.7), per (point, draw)
    pair and grouped per point by outcome.

    Each ROM's own X comes from that pair's own BFS through that ROM's Load
    Point Scaler (as the twin computes it), so a K or Fuel Comp change reaches
    the trims' load column and 0xFFFF27C6, which is computed per ROM at its
    own X (a range across the swept 0xFFFF1B24, ``charge_word_1b24_unresolved``).
    A pair whose X, BFS or phi moved moves 1B24's inputs (0xFFFF1736 reads X,
    0xFFFF175C reads BFS, 0xFFFF26C0 follows the Target AFR lookup; none is
    modelled), so 1B24 is swept on each ROM independently and the pair names
    ``charge_word_inputs_moved`` with its ``charge_word_routes``; a moved BFS
    makes a 0xFFFF279A that is not provably 0 unevaluable
    (``term_279a_unmodelled``). A pair whose Target AFR phi moved, or whose X
    moved where either ROM's gated Target AFR byte may enrich
    (:func:`_lookup_byte`; :class:`EnrichmentRetardCals`), is held
    (``enrichment_retard_unmodelled``): the retard's cap 0xFFFF174C reads X. A change whose route to
    ``ignition_timing`` runs only through BFS and X (:func:`_carried_by_points`)
    is accounted for that way; any other change that reaches it
    (:func:`timing_reach_reasons`) leaves every pair ``unevaluable`` with its
    reasons, the trim term's change still shown. Design points carry no
    logged timing, so the absolute is never given here."""
    if not isinstance(result, MonteCarloResult) or not isinstance(design, SimDesign):
        raise SimulationRefusalError(
            "not_a_monte_carlo_result", "the timing points take the run's result and design"
        )
    prov = result.provenance
    for name, got in (
        ("design_sha256", design.sha256()),
        ("base_image_sha256", sha256_hex(base_image)),
        ("candidate_image_sha256", sha256_hex(candidate_image)),
    ):
        if prov.get(name) != got:
            raise SimulationRefusalError(
                "design_mismatch", f"{name} {got[:12]} is not the run's {prov.get(name)}"
            )
    reach = [
        r
        for r in timing_reach_reasons(kit, base_image, candidate_image, slot=slot)
        if not (
            r.startswith(f"{TIMING_INPUT_CHANGED}:") and _carried_by_points(kit, r.split(":", 1)[1])
        )
    ]
    tb, tc = (
        timing_tables(base_image, kit.rom_map, slot=slot),
        timing_tables(candidate_image, kit.rom_map, slot=slot),
    )
    lps = (
        _load_point_scaler(kit, base_image, slot=slot),
        _load_point_scaler(kit, candidate_image, slot=slot),
    )
    bit = kit.twin.inputs.forced_column_flag.bit
    bfs = (result.base["base_fuel_schedule"], result.candidate["base_fuel_schedule"])
    phi = (result.base["target_phi"], result.candidate["target_phi"])
    rows: list[dict[str, Any]] = []
    for i, p in enumerate(design.points):
        word = rpm_word(p.rpm, kit.contract)
        pedal = bool((p.pedal_flag >> bit) & 1)
        outcomes: Counter[str] = Counter()
        detail: dict[str, dict[str, Any]] = {}
        # ``ignition_timing_at`` is a pure function of the point's own rpm word,
        # coolant and pedal flag and of what each pair gives it (the two X, the
        # two moved flags, the two lookup bytes), and X is a quantized byte, so
        # the draws of one point repeat those inputs. Each distinct input is
        # computed once; the point's outcome (the dict and its JSON key) is
        # shared by every pair that gave it. Per point, never across points, so
        # no two rows hold the same dict or list.
        memo: dict[tuple[int, int, bool, bool, int | None, int | None], tuple[str, dict[str, Any]]]
        memo = {}
        not_computed: tuple[str, dict[str, Any]] | None = None
        for k in range(result.draws):
            words = (bfs[0][i, k], bfs[1][i, k])
            if not all(math.isfinite(w) for w in words):
                if not_computed is None:
                    at: dict[str, Any] = {
                        "status": "unevaluable",
                        "delta": None,
                        "delta_min": None,
                        "delta_max": None,
                        "trim_term_delta": None,
                        "term_27c6_delta": None,
                        "term_279a": None,
                        "charge_word_routes": None,
                        "reasons": [X_NOT_COMPUTED],
                        "x_base": None,
                        "x_candidate": None,
                    }
                    not_computed = (json.dumps(at, sort_keys=True), at)
                key, at = not_computed
            else:
                xb = x_from_bfs(int(words[0]), lps[0], kit.twin)
                xc = x_from_bfs(int(words[1]), lps[1], kit.twin)
                pb, pc = float(phi[0][i, k]), float(phi[1][i, k])
                moved = math.isfinite(pb) != math.isfinite(pc) or (math.isfinite(pb) and pb != pc)
                bfs_moved = int(words[0]) != int(words[1])
                lookup = (_lookup_byte(kit, pb), _lookup_byte(kit, pc))
                inputs = (xb, xc, moved, bfs_moved, *lookup)
                if inputs not in memo:
                    full = ignition_timing_at(
                        tb,
                        tc,
                        state,
                        rpm_word=word,
                        x_base=xb,
                        x_candidate=xc,
                        coolant_c=p.coolant_c,
                        pedal_flag=pedal,
                        phi_moved=moved,
                        bfs_moved=bfs_moved,
                        lookup_bytes=lookup,
                    )
                    at = {key: full[key] for key in _POINT_KEYS}
                    at.update(x_base=xb, x_candidate=xc)
                    if reach:
                        at.update(
                            status="unevaluable",
                            delta=None,
                            delta_min=None,
                            delta_max=None,
                            reasons=list(dict.fromkeys([*at["reasons"], *reach])),
                        )
                    memo[inputs] = (json.dumps(at, sort_keys=True), at)
                key, at = memo[inputs]
            outcomes[key] += 1
            detail[key] = at
        rows.append(
            {
                "point": i,
                "rpm": p.rpm,
                "rpm_word": word,
                "coolant_c": p.coolant_c,
                "pedal_flag": pedal,
                "outcomes": [{**detail[key], "draws": n} for key, n in sorted(outcomes.items())],
            }
        )
    return rows


__all__ = [
    "BASE_TIMING_TABLE_IDS",
    "CHARGE_WORD_BAND",
    "CHARGE_WORD_INPUTS_MOVED",
    "CHARGE_WORD_NEUTRAL",
    "CHARGE_WORD_UNRESOLVED",
    "COOLANT_BYTE_OFFSET",
    "ENRICHMENT_RETARD_UNMODELLED",
    "HIGH_DET_FORCED_BY_KS_FAULT",
    "TERM_1512_UNMODELLED",
    "TERM_279A_TABLE_IDS",
    "TERM_279A_UNMODELLED",
    "TIMING_INPUT_CHANGED",
    "TIMING_MODEL_OUTPUT",
    "TIMING_OUTPUT",
    "TIMING_STATE_UNSTATED",
    "BaseTimingImage",
    "EnrichmentRetardCals",
    "KnockControl",
    "TimingState",
    "TimingTables",
    "base_timing_image",
    "base_timing_rom_ids",
    "charge_word_routes",
    "charge_word_sweep",
    "coolant_byte",
    "coolant_rescaled_byte",
    "ignition_timing_at",
    "ignition_timing_block",
    "ignition_timing_cells",
    "ignition_timing_points",
    "timing_cell_summary",
    "timing_reach_reasons",
    "timing_tables",
]
