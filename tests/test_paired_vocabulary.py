"""One declaration each: the point-source vocabulary, the fill byte, the lumped scale (R25.8).

The rail and battery source labels were declared in ``paired_scenarios`` (as
literals), in ``sim_design`` (again, inline, in a different order) and in
``sim_montecarlo`` (twice more, as identity dicts whose only job was to narrow a
``str``). ``"fuel_comp_load_byte"`` was a constant in one module, an alias in two
and a bare literal in two more; ``"stoich_air_per_open_ms"`` a literal in three
files and a constant in a fourth; ``fuel_plant_eval`` multiplied by a literal
``16384`` where ``injector_pulse.PHI_Q14`` exists. A design is hashed, so every
name below is also pinned to the hash it had before the types moved.
"""

from __future__ import annotations

import typing
from typing import Any, get_args

import pytest

from src.analysis import (
    fuel_plant,
    fuel_plant_eval,
    paired_scenarios,
    paired_steady,
    sim_cells,
    sim_design,
    sim_montecarlo,
)
from src.analysis.injector_pulse import PHI_Q14
from src.analysis.sim_contract import SimulationRefusalError
from src.analysis.sim_design import DesignPoint, GridEnvironment, SimDesign


def _annotation_args(model: Any, field: str) -> tuple[Any, ...]:
    return get_args(model.model_fields[field].annotation)


def test_the_design_point_takes_its_source_vocabulary_from_the_operating_point() -> None:
    assert _annotation_args(DesignPoint, "rail_kpa_source") == get_args(paired_scenarios.RailSource)
    assert _annotation_args(DesignPoint, "battery_v_source") == get_args(
        paired_scenarios.BatterySource
    )
    assert _annotation_args(GridEnvironment, "rail_kpa_source") == get_args(
        paired_scenarios.GridRailSource
    )
    # The point's own fields are typed by the same aliases.
    hints = typing.get_type_hints(paired_scenarios.OperatingPoint)
    assert hints["rail_kpa_source"] is paired_scenarios.RailSource
    assert hints["battery_v_source"] is paired_scenarios.BatterySource
    assert hints["map_kpa_source"] is paired_scenarios.MapSource
    assert hints["maf_gps_source"] is paired_scenarios.MafSource


def test_a_grid_may_state_only_the_rail_sources_a_point_may() -> None:
    assert set(get_args(paired_scenarios.GridRailSource)) <= set(
        get_args(paired_scenarios.RailSource)
    )


def test_the_monte_carlo_keeps_no_copy_of_the_vocabulary() -> None:
    for name in ("_RAIL_SOURCES", "_BATTERY_SOURCES"):
        assert not hasattr(sim_montecarlo, name)


def test_an_unknown_source_names_the_one_vocabulary() -> None:
    with pytest.raises(SimulationRefusalError) as caught:
        sim_montecarlo._known_source(3, "rail", "guessed", get_args(paired_scenarios.RailSource))
    assert caught.value.reason == "rail_source_unknown"
    assert str(sorted(get_args(paired_scenarios.RailSource))) in str(caught.value)
    assert (
        sim_montecarlo._known_source(
            0, "battery", "unmeasured", get_args(paired_scenarios.BatterySource)
        )
        == "unmeasured"
    )


def test_the_fill_byte_and_the_lumped_scale_have_one_owner_each() -> None:
    assert sim_montecarlo.FILL_BYTE is paired_steady.FILL_BYTE
    assert vars(paired_scenarios)["FILL_BYTE"] is paired_steady.FILL_BYTE
    assert sim_montecarlo.LUMPED_SCALE is fuel_plant.LUMPED_SCALE
    assert vars(paired_scenarios)["LUMPED_SCALE"] is fuel_plant.LUMPED_SCALE
    assert vars(fuel_plant_eval)["LUMPED_SCALE"] is fuel_plant.LUMPED_SCALE
    assert fuel_plant.LUMPED_SCALE in fuel_plant.PLANT_READS
    assert not hasattr(paired_scenarios, "_LOAD_BYTE")
    # ``Coordinate`` is a type, so it cannot name the constant: pin that it agrees.
    assert paired_steady.FILL_BYTE in get_args(sim_cells.Coordinate)


def test_the_phi_scale_the_pulse_chain_reads_is_the_one_the_evaluator_multiplies_by() -> None:
    assert vars(fuel_plant_eval)["PHI_Q14"] is PHI_Q14


def test_the_monte_carlo_point_has_a_name_of_its_own() -> None:
    assert len({sim_montecarlo.McPoint, sim_design.DesignPoint}) == 2
    assert not hasattr(sim_montecarlo, "DesignPoint")
    assert (
        typing.get_type_hints(sim_montecarlo.MonteCarloDesign)["points"]
        == tuple[sim_montecarlo.McPoint, ...]
    )


# -- the persisted design hash did not move ------------------------------------------


def _hand_built_design() -> SimDesign:
    """A grid design written out by value (no data file, no plant), so its hash
    depends on the schema alone."""
    point = DesignPoint(
        index=0,
        cell_row=0,
        cell_col=0,
        rpm=800.0,
        maf_gps=3.5,
        maf_source="speed_density_capped:plant_model",
        baro_kpa=81.0,
        iat_c=25.0,
        coolant_c=88.0,
        battery_v=14.0,
        battery_v_source="stated",
        rail_kpa=350.0,
        rail_kpa_source="working_assumption",
        map_kpa=0.0,
        map_kpa_source="speed_density_capped",
        throttle_pct=2.0,
        throttle_pct_lo=2.0,
        throttle_pct_hi=2.0,
        throttle_pct_source="stated",
        pedal_flag=0,
        pedal_flag_source="stated",
        fill_byte_lo=40,
        fill_byte_hi=44,
        fill_byte_source="grid cell",
        weight=1.0,
        regime="closed_loop",
    )
    return SimDesign(
        schema_version=1,
        kind="grid",
        vehicle_profile="fixture",
        base_revision="FIXTURE-1",
        base_image_sha256="b" * 64,
        plant_version="fuel-mv-1",
        plant_file_sha256="c" * 64,
        plant_baseline_sha256="d" * 64,
        manifold_model="speed_density_capped",
        weight_basis="grid_uniform",
        grid=sim_design.GridSpec(
            rpm_edges=[400.0, 1200.0],
            load_edges=[0.0, 50.0],
            load_axis="fuel_comp_load",
            load_unit="percent",
            load_basis="fill_fraction_as_manifold_ratio",
            environment=GridEnvironment(
                baro_kpa=81.0,
                iat_c=25.0,
                coolant_c=88.0,
                battery_v=14.0,
                rail_kpa=350.0,
                rail_kpa_source="working_assumption",
                throttle_pct=2.0,
                pedal_flag=0,
            ),
        ),
        reads=1,
        plant_states={"eligible": 1},
        placement={"placed": 1},
        eligible_dwell_s=1.0,
        unplaced_dwell_s={},
        assumptions=["fixture"],
        points=[point],
    )


#: ``_hand_built_design().sha256()`` at HEAD before R25.8 (the aliases, the
#: renamed Monte Carlo point and the shared literals), computed by the old types.
HAND_BUILT_DESIGN_SHA256 = "49a8d7dac9352277b1f4e5672d6aa5da224e2d48db8ee529779a0b1b562f6d6c"


def test_a_designs_hash_is_the_one_it_had_before_the_types_moved() -> None:
    assert _hand_built_design().sha256() == HAND_BUILT_DESIGN_SHA256


def test_the_design_a_run_reads_back_is_the_design_that_was_written() -> None:
    design = _hand_built_design()
    again = SimDesign.model_validate_json(design.model_dump_json())
    assert again.sha256() == design.sha256()
    adapted = sim_montecarlo.MonteCarloDesign.from_sim_design(design)
    (point,) = adapted.points
    assert isinstance(point, sim_montecarlo.McPoint)
    assert (point.point.rail_kpa_source, point.point.battery_v_source) == (
        "working_assumption",
        "stated",
    )
