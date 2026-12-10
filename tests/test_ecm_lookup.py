"""The ECM lookup kernel (E02.4) against hand-computed vectors.

Every expected value below was worked by hand from the firmware's arithmetic
(``docs/ecu-firmware-analysis.md``, "Target AFR lookup, decoded") on the
ZS44A-20260920 Map 1 table as committed in ``afr_calibration.yaml``, not by
running the kernel. Truncation toward the first operand is the property a
float re-implementation would lose, so several vectors sit where rounding to
nearest gives a different count.
"""

from __future__ import annotations

import math

import pytest

from src.analysis import rom_trace
from src.decode import ecm_lookup
from src.decode.ecm_lookup import (
    AxisHit,
    interpolate_q16,
    lookup_2d,
    search_axis,
)

#: ZS44A-20260920 Map 1 (afr_calibration.yaml raw_values, == image slot 1).
TABLE = [
    [0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x92],
    [0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x95],
    [0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x95],
    [0x80, 0x80, 0x80, 0x80, 0x8E, 0x90, 0x90, 0x95],
    [0x80, 0x80, 0x80, 0x93, 0x96, 0x95, 0x95, 0x95],
    [0x80, 0x80, 0x90, 0x93, 0x96, 0x99, 0x99, 0x99],
    [0x80, 0x8B, 0x97, 0x99, 0x9D, 0x9B, 0x9B, 0x9B],
    [0x93, 0x98, 0x9D, 0xA0, 0xA3, 0x9F, 0x9F, 0x9F],
]
#: The rpm axis bytes 18 20 28 38 48 50 58 68 (hex), compared as byte x 4.
RPM = [b * 4 for b in (0x18, 0x20, 0x28, 0x38, 0x48, 0x50, 0x58, 0x68)]
#: The raw BFS axis, compared with the load byte directly.
LOAD = [0x34, 0x44, 0x5D, 0x64, 0x6C, 0x6E, 0x7F, 0x80]


def _hit(breakpoints: list[int], value: int) -> AxisHit:
    """``search_axis`` for a value the test knows is on the axis."""
    hit = search_axis(breakpoints, value)
    assert hit is not None
    return hit


# -- axis search ------------------------------------------------------------------


def test_a_value_on_a_breakpoint_is_that_index_with_no_fraction() -> None:
    hit = search_axis(LOAD, 0x5D)
    assert hit == AxisHit(index=2, numerator=0, span=1, edge=None)
    assert hit.fraction_q16 == 0
    # The top breakpoint itself is a hit, not a clamp.
    assert search_axis(LOAD, 0x80) == AxisHit(index=7, numerator=0, span=1, edge=None)


def test_a_value_between_breakpoints_is_the_lower_index_and_a_q16_fraction() -> None:
    # 0x64..0x6C spans 8 counts; 0x68 is half way: (4 << 16) // 8.
    hit = _hit(LOAD, 0x68)
    assert (hit.index, hit.fraction_q16, hit.edge) == (3, 32768, None)
    # 0x6C..0x6E spans 2: 0x6D is (1 << 16) // 2.
    assert _hit(LOAD, 0x6D).fraction_q16 == 32768
    # 0x34..0x44 spans 16: 0x35 is 65536 // 16 = 4096; 0x43 is 15 x 4096.
    assert _hit(LOAD, 0x35).fraction_q16 == 4096
    assert _hit(LOAD, 0x43).fraction_q16 == 61440
    # rpm word 300 (3,750 rpm) sits 12 of 32 counts past 288: (12 << 16) // 32.
    assert _hit(RPM, 300).fraction_q16 == 24576


def test_the_fraction_truncates_like_the_firmware_divide() -> None:
    # 0x44..0x5D spans 25: (1 << 16) / 25 = 2621.44 -> 2621, never 2622.
    assert _hit(LOAD, 0x45).fraction_q16 == 2621
    # rpm word 129 is 1 of 32 counts past 128: 2048 exactly.
    assert _hit(RPM, 129).fraction_q16 == 2048


def test_past_either_end_the_search_clamps_and_names_the_edge() -> None:
    below = _hit(LOAD, 0x10)
    assert (below.index, below.fraction_q16, below.edge) == (0, 0, "below")
    above = _hit(LOAD, 0xFF)
    assert (above.index, above.fraction_q16, above.edge) == (7, 0, "above")
    assert _hit(RPM, 2000).edge == "above"


def test_an_empty_axis_or_a_non_finite_value_has_no_position() -> None:
    assert search_axis([], 3) is None
    assert search_axis(LOAD, math.nan) is None


def test_float_positions_come_from_the_same_search() -> None:
    hit = search_axis([1200.0, 1600.0, 2000.0], 1500.0)
    assert hit is not None and hit.position == pytest.approx(0.75)
    with pytest.raises(ValueError, match="integer"):
        _ = search_axis([1.5, 2.5], 2.0).fraction_q16  # type: ignore[union-attr]


# -- the nearest breakpoint (R25.10) -----------------------------------------------


def _integer_rule(hit: AxisHit) -> int:
    """``sim_cells.nearest_index`` as it stood before R25.10, verbatim: the
    integer weight rule, an exact half going to the lower breakpoint."""
    if not hit.numerator:
        return hit.index
    return hit.index + 1 if 2 * hit.numerator > hit.span else hit.index


def _position_rule(position: float) -> int:
    """``rom_trace.nearest_cell_index`` as it stood before R25.10, verbatim."""
    lower = math.floor(position)
    return int(lower if position - lower <= 0.5 else lower + 1)


def test_the_nearest_breakpoint_is_the_larger_weight_and_an_exact_half_goes_low() -> None:
    axis = [32, 64, 96, 160]
    assert [ecm_lookup.nearest_breakpoint(axis, v) for v in (48, 49, 80, 81, 128, 129)] == [
        0,
        1,
        1,
        2,
        2,
        3,
    ]
    assert [ecm_lookup.nearest_breakpoint(axis, v) for v in (32, 64, 96, 160)] == [0, 1, 2, 3]
    # Past either end the lookup clamps, and so does the nearest breakpoint.
    assert ecm_lookup.nearest_breakpoint(axis, 0) == 0
    assert ecm_lookup.nearest_breakpoint(axis, 10_000) == 3
    assert [search_axis(axis, v).nearest for v in (48, 49)] == [0, 1]  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "axis",
    [
        [32 * (i + 1) for i in range(16)],  # Fuel Comp's rpm axis, as compared
        [16 * i for i in range(16)],  # its load axis
        list(RPM),
        list(LOAD),
        [0, 1, 2, 3],
        [5, 6, 9, 200, 1000, 4096, 30000, 65535],  # a 16-bit word axis with uneven gaps
    ],
    ids=["fuel_comp_rpm", "fuel_comp_load", "rpm", "load", "unit_steps", "word_axis"],
)
def test_the_one_rule_is_the_integer_weight_rule_on_every_whole_count(axis: list[int]) -> None:
    """The two rules the item folded agree wherever the integer one is defined:
    every whole count from below the axis to past its top."""
    for value in range(-3, axis[-1] + 4):
        hit = search_axis(axis, value)
        assert hit is not None
        assert hit.nearest == _integer_rule(hit), (axis, value)
        assert hit.nearest == _position_rule(float(hit.position)), (axis, value)
        assert ecm_lookup.nearest_breakpoint(axis, value) == hit.nearest


def test_the_one_rule_is_the_position_rule_on_a_float_axis() -> None:
    """A float coordinate ties low at an exactly representable half, as the page
    does, and decides every other position the way the old position rule did."""
    axis = [8.0, 12.0, 16.0, 20.0]
    for value in (6.0, 8.0, 9.9, 10.0, 10.0000001, 12.0, 14.0, 15.999, 18.0, 18.01, 25.0):
        hit = search_axis(axis, value)
        assert hit is not None
        assert hit.nearest == _position_rule(float(hit.position)), value
    assert [search_axis(axis, v).nearest for v in (10.0, 14.0, 18.0)] == [0, 1, 2]  # type: ignore[union-attr]
    # A decimal axis: noise at a decimal midpoint is decided as it always was.
    decimal = [9.41, 39.48, 58.28, 82.13]
    for value in (24.445, 48.88, 70.205, 24.4450001, 24.4449999):
        hit = search_axis(decimal, value)
        assert hit is not None and hit.nearest == _position_rule(float(hit.position)), value


def test_the_nearest_breakpoint_refuses_what_the_search_refuses() -> None:
    with pytest.raises(ValueError, match="nearest"):
        ecm_lookup.nearest_breakpoint([], 3)
    with pytest.raises(ValueError, match="nearest"):
        ecm_lookup.nearest_breakpoint(LOAD, math.nan)


def test_the_old_public_paths_are_this_function() -> None:
    from src.analysis import sim_cells

    assert sim_cells.nearest_breakpoint is ecm_lookup.nearest_breakpoint
    assert not hasattr(sim_cells, "nearest_index")
    assert not hasattr(rom_trace, "nearest_index")
    assert not hasattr(rom_trace, "nearest_cell_index")


def test_the_rom_maps_cell_is_the_hits_nearest_breakpoint() -> None:
    axes = rom_trace.TraceAxes(
        x=[float(v) for v in LOAD], y=[1200.0, 1600.0], x_display=[0.0] * 8, y_display=[0.0] * 2
    )
    for x in range(0, 300, 7):
        for y in (1000.0, 1200.0, 1399.0, 1400.0, 1401.0, 1600.0, 1900.0):
            cell = rom_trace.ecm_cell(axes, float(x), y, clamp=True)
            assert cell is not None
            assert (cell.column, cell.row) == (
                ecm_lookup.nearest_breakpoint(axes.x, float(x)),
                ecm_lookup.nearest_breakpoint(axes.y, y),
            )


# -- interpolation ----------------------------------------------------------------


def test_interpolation_truncates_toward_the_first_operand_both_ways() -> None:
    # 18 x 0.875 = 15.75: up from 128 truncates to +15 (nearest would be 16).
    assert interpolate_q16(128, 146, 57344) == 143
    # Down from 146 truncates toward 146: 146 - 15 = 131 (nearest 130).
    assert interpolate_q16(146, 128, 57344) == 131
    # 3 x 0.333 = 0.99997: no step at all, in either direction.
    assert interpolate_q16(128, 131, 21845) == 128
    assert interpolate_q16(131, 128, 21845) == 131
    assert interpolate_q16(150, 150, 40000) == 150


# -- the 2-D lookup ---------------------------------------------------------------


def test_a_cell_on_both_breakpoints_reads_that_cell_alone() -> None:
    result = lookup_2d(TABLE, RPM, LOAD, 288, 0x6C)
    assert (result.value, result.cells) == (0x96, ((4, 4),))


def test_an_interior_point_reads_four_cells_rows_then_columns() -> None:
    # rpm 256 (3,200): row 3, half way to row 4. load 0x6D: column 4, half way.
    # Row 3: 0x8E -> 0x90 by half = 143. Row 4: 0x96 -> 0x95 by half = 150
    # (truncated toward 150). Then 143 -> 150 by half = 146.
    result = lookup_2d(TABLE, RPM, LOAD, 256, 0x6D)
    assert result.value == 146
    assert result.cells == ((3, 4), (3, 5), (4, 4), (4, 5))
    assert (result.row_fraction, result.column_fraction) == (32768, 32768)


def test_a_point_on_a_column_breakpoint_interpolates_down_the_column_only() -> None:
    # rpm word 408 is 56 of 64 counts past 352 (frac 57344). Column 0:
    # 0x80 -> 0x93 = 19 x 0.875 = 16.625, truncated: 144 (nearest: 145).
    result = lookup_2d(TABLE, RPM, LOAD, 408, 0x34)
    assert (result.value, result.cells) == (144, ((6, 0), (7, 0)))


def test_a_point_on_a_row_breakpoint_interpolates_along_the_row_only() -> None:
    # Row 6 (rpm 352), load 0x45: 0x8B -> 0x97 by 2621/65536 = 12 x 0.04 = 0.48 -> 0.
    result = lookup_2d(TABLE, RPM, LOAD, 352, 0x45)
    assert (result.value, result.cells) == (0x8B, ((6, 1), (6, 2)))


def test_edges_clamp_to_the_last_row_and_column() -> None:
    # Past the top of both axes: the corner, with no interpolation.
    corner = lookup_2d(TABLE, RPM, LOAD, 600, 0xFF)
    assert (corner.value, corner.cells) == (0x9F, ((7, 7),))
    assert (corner.row.edge, corner.column.edge) == ("above", "above")
    # Below both: the first cell.
    assert lookup_2d(TABLE, RPM, LOAD, 10, 0).value == 0x80
    # The pedal-enrichment branch: load 0xFF reads the last column at any rpm
    # between rows 1 and 4 as 0x95 (phi 1.1640625).
    for rpm_word in (128, 236, 276, 288):
        assert lookup_2d(TABLE, RPM, LOAD, rpm_word, 0xFF).value == 0x95


def test_a_fractional_coordinate_is_refused_not_truncated() -> None:
    with pytest.raises(ValueError, match="whole raw count"):
        lookup_2d(TABLE, RPM, LOAD, 236, 25.0859)  # type: ignore[arg-type]


def test_a_table_that_does_not_fit_its_axes_is_refused() -> None:
    with pytest.raises(ValueError, match="shape"):
        lookup_2d(TABLE[:7], RPM, LOAD, 236, 0x40)


# -- one kernel ---------------------------------------------------------------------


def test_the_rom_maps_ecm_cell_uses_this_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """W05.1's ECM cell and the twin share one axis search (E02.4)."""
    calls: list[float] = []
    real = ecm_lookup.search_axis

    def spy(breakpoints, value):
        calls.append(value)
        return real(breakpoints, value)

    monkeypatch.setattr(rom_trace, "search_axis", spy)
    axes = rom_trace.TraceAxes(
        x=[float(v) for v in LOAD],
        y=[1200.0, 1600.0],
        x_display=[0.0] * 8,
        y_display=[1200.0, 1600.0],
    )
    cell = rom_trace.ecm_cell(axes, 0x68, 1400.0, clamp=True)
    assert cell is not None and (cell.column, cell.row) == (3, 0)
    assert calls == [0x68, 1400.0]
