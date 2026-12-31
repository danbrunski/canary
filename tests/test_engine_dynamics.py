"""E07.5: dynamic plant stages -- stage 1 (manifold mass/energy balance and
cylinder breathing), every stage's derived standing, and the claims a result
may not make.

The real profile's contract and plants are loaded; acceptance clauses are
shown on them, and the refusals by mutating the contract in memory.
"""

from __future__ import annotations

import copy
import dataclasses
import functools
from typing import Any

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from src.analysis.engine_dynamics import (
    CaseConvergence,
    ConvergenceReport,
    SubsystemStanding,
    breathing_bound,
    charge_fraction,
    check_internal_models,
    check_reference,
    claim_chain,
    claim_refusals,
    consistency,
    contract_step_s,
    convergence_study,
    hold_gap_on_grid,
    hold_on_grid,
    integrate,
    load_manifold_kit,
    replay_manifold,
    require_claim,
    resolve_manifold,
    rollout_blockers,
    standings,
    subsystem_standing,
    volume_from_pressure_tau,
)
from src.analysis.fuel_plant import (
    KELVIN,
    air_per_event_g,
    load_fuel_plant,
    manifold_pressure_speed_density,
    plant_qualification,
)
from src.analysis.sim_contract import (
    CONTRACT_FILE,
    SimContract,
    SimulationRefusalError,
)
from src.paths import REPO_ROOT
from src.yaml_load import load_yaml

PROFILE = REPO_ROOT / "data" / "nissan-xterra-2008"
HW = "na_stock_injectors_2026_10"


@pytest.fixture(scope="module")
def kit() -> Any:
    return load_manifold_kit(PROFILE)


@pytest.fixture(scope="module")
def study(kit: Any) -> ConvergenceReport:
    """The real refinement study (seconds): only the two study tests use it."""
    contract, manifold, fuel = kit
    return convergence_study(contract, manifold, fuel)


def _passing_stub(contract: SimContract, *, passed: bool = True) -> ConvergenceReport:
    """A report standing in for the real study where the study is not what
    is under test (it says passed for the contract's own step and check)."""
    sub = contract.subsystem("manifold_breathing")
    assert sub.numerical is not None
    case = CaseConvergence("stub", 6500.0, 0.01, (0.0,), (0.0,), (), 4.0, 0.0, 0.0, 0.0, passed, ())
    return ConvergenceReport(
        contract_step_s(contract),
        contract.solver.method,
        tuple(sub.numerical.refinement),
        sub.numerical,
        (case,),
    )


@functools.cache
def _parsed_contract() -> dict[str, Any]:
    parsed: dict[str, Any] = load_yaml((PROFILE / CONTRACT_FILE).read_text())
    return parsed


def _raw() -> dict[str, Any]:
    """A fresh, mutable copy of the profile's contract (parsed once)."""
    return copy.deepcopy(_parsed_contract())


def _sub(raw: dict[str, Any], sub_id: str) -> dict[str, Any]:
    sub: dict[str, Any] = next(s for s in raw["subsystems"] if s["id"] == sub_id)
    return sub


def _all_validated(contract: SimContract) -> dict[str, SubsystemStanding]:
    return {s.id: SubsystemStanding(s.id, True, None, True, ()) for s in contract.subsystems}


# -- the contract's stages ------------------------------------------------------------


def test_every_plant_quantity_belongs_to_exactly_one_declared_stage(kit: Any) -> None:
    contract, _, _ = kit
    owned = [q for s in contract.subsystems for q in s.computes]
    plant = {q.id for q in contract.quantities if q.kind in ("plant", "actuator")}
    assert sorted(owned) == sorted(plant)
    owner = contract.subsystem_of("manifold_pressure")
    assert owner is not None and owner.id == "manifold_breathing"
    raw = _raw()
    raw["subsystems"] = [s for s in raw["subsystems"] if s["id"] != "manifold_breathing"]
    with pytest.raises(ValidationError, match="belong to no subsystem"):
        SimContract.model_validate(raw)
    raw = _raw()
    _sub(raw, "fuel_rail")["computes"].append("manifold_pressure")
    with pytest.raises(ValidationError, match="computed by both"):
        SimContract.model_validate(raw)
    raw = _raw()
    _sub(raw, "fuel_rail")["computes"].append("target_phi_word")
    with pytest.raises(ValidationError, match="not a declared plant or actuator"):
        SimContract.model_validate(raw)


def test_a_built_stage_declares_its_envelope_and_a_stateful_one_its_numerics() -> None:
    raw = _raw()
    del _sub(raw, "manifold_breathing")["applicability"]
    with pytest.raises(ValidationError, match="applicability is required"):
        SimContract.model_validate(raw)
    raw = _raw()
    del _sub(raw, "manifold_breathing")["numerical"]
    with pytest.raises(ValidationError, match="step-size refinement"):
        SimContract.model_validate(raw)
    raw = _raw()
    sub = _sub(raw, "engine_thermal")
    sub["references"], sub["required_measurements"] = [], []
    with pytest.raises(ValidationError, match="name what would validate it"):
        SimContract.model_validate(raw)


# -- stage 1 physics ---------------------------------------------------------------------


def test_the_steady_manifold_is_the_fuel_plants_speed_density_at_the_same_ve(kit: Any) -> None:
    contract, manifold, fuel = kit
    params = resolve_manifold(manifold, fuel)
    # One assumption, read from the fuel plant's registry, never restated.
    wa = fuel.registry.get("manifold_pressure").working_assumption
    assert params.volumetric_efficiency == wa.value
    maf, rpm, iat, baro = 30.0, 2500.0, 30.0, 80.0
    trace = integrate(
        np.full(400, maf), rpm, iat, [params], step_s=0.00128, method=contract.solver.method
    )
    air = air_per_event_g(maf, rpm, fuel.geometry)
    sd = manifold_pressure_speed_density(
        air, iat, baro, fuel.geometry, params.volumetric_efficiency
    )
    assert trace.map_kpa[-1, 0] == pytest.approx(float(sd), rel=1e-12)
    assert trace.cylinder_gps[-1, 0] == pytest.approx(maf, rel=1e-12)
    assert trace.temp_k[-1, 0] == pytest.approx(iat + KELVIN, rel=1e-12)
    with pytest.raises(SimulationRefusalError, match="override_outside_bracket"):
        resolve_manifold(manifold, fuel, overrides={"volumetric_efficiency": 1.2})


def test_limiting_cases_no_inflow_empties_at_tau_and_isothermal_holds_temperature(
    kit: Any,
) -> None:
    contract, manifold, fuel = kit
    adia = resolve_manifold(manifold, fuel)
    iso = resolve_manifold(manifold, fuel, energy_balance="isothermal")
    rpm, h = 2000.0, 0.00128
    tau = float(adia.tau_s(rpm))
    n = int(3 * tau / h)
    trace = integrate(
        np.zeros(n),
        rpm,
        25.0,
        [adia, iso],
        step_s=h,
        method="rk4",
        initial_mass_g=[10.0, 10.0],
        initial_temp_k=[298.15, 298.15],
    )
    exact = 10.0 * np.exp(-trace.t_s / tau)
    # The mass equation is the same in both forms and exact to rk4's order.
    assert np.max(np.abs(trace.mass_g[:, 0] - exact)) < 1e-7
    assert np.max(np.abs(trace.mass_g[:, 1] - exact)) < 1e-7
    assert np.all(trace.temp_k[:, 1] == pytest.approx(298.15))
    # An emptying adiabatic manifold expands and cools.
    assert trace.temp_k[-1, 0] < 298.15 - 10.0


def test_manifold_pressure_responds_at_tau_over_gamma_and_a_map_step_volume_uses_it(
    kit: Any,
) -> None:
    """M01.19: under the adiabatic law pressure is first order at tau / gamma
    (exactly), the mass at about tau; isothermal, both at tau. A volume read
    from a MAP step through tau's own formula comes out gamma too small."""
    contract, manifold, fuel = kit
    adia = resolve_manifold(manifold, fuel)
    iso = resolve_manifold(manifold, fuel, energy_balance="isothermal")
    assert (adia.volume_l, adia.volumetric_efficiency, adia.displacement_l) == (4.0, 0.7, 3.954)
    rpm, h = 2500.0, 0.00128
    tau = float(adia.tau_s(rpm))
    assert tau == pytest.approx(0.0694, abs=5e-5)
    assert float(adia.pressure_tau_s(rpm)) == pytest.approx(tau / 1.4)
    assert float(iso.pressure_tau_s(rpm)) == pytest.approx(tau)
    # 14 tau: the end is settled to 1e-6, so normalizing by it does not move
    # the 63 % crossing (6 tau leaves 0.25 % and reads 0.4 % early).
    n = int(14 * tau / h) + 2
    flow = np.r_[2.0, np.full(n - 1, 6.0)]
    trace = integrate(flow, rpm, 25.0, [adia, iso], step_s=h, method="rk4")
    t = trace.t_s - h  # the step enters on the first update

    def rise_63(x: np.ndarray) -> float:
        f = (x - x[0]) / (x[-1] - x[0])
        k = int(np.argmax(f >= 1 - np.exp(-1)))
        return float(np.interp(1 - np.exp(-1), f[k - 1 : k + 1], t[k - 1 : k + 1]))

    assert rise_63(trace.map_kpa[:, 0]) == pytest.approx(0.04955, abs=5e-5)
    assert rise_63(trace.map_kpa[:, 0]) == pytest.approx(float(adia.pressure_tau_s(rpm)), rel=2e-3)
    assert rise_63(trace.mass_g[:, 0]) == pytest.approx(tau, rel=0.01)
    assert rise_63(trace.map_kpa[:, 1]) == pytest.approx(tau, rel=2e-3)
    for column, params in enumerate((adia, iso)):
        form = params.energy_balance
        measured = rise_63(trace.map_kpa[:, column])
        volume = volume_from_pressure_tau(
            measured,
            rpm,
            volumetric_efficiency=params.volumetric_efficiency,
            displacement_l=params.displacement_l,
            gamma=params.gamma,
            energy_balance=form,
        )
        assert volume == pytest.approx(4.0, rel=3e-3), form
    # The mass-filling formula read on the adiabatic MAP step: 1.4x too small.
    naive = rise_63(trace.map_kpa[:, 0]) * 0.7 * 3.954 * rpm / 120.0
    assert 4.0 / naive == pytest.approx(1.4, rel=3e-3)


def test_consistency_holds_a_correct_trace_and_fails_a_mutated_integrator(kit: Any) -> None:
    """The check re-steps every stored state with its own code and holds the
    reported cylinder flow to the breathing law: it is not an identity of the
    integrator. Mutations emulate the integrator drawing 1.7x the breathing
    law's air, and booking 0.6x the energy rate."""
    _, manifold, fuel = kit
    params = resolve_manifold(manifold, fuel)
    maf = np.r_[np.full(50, 8.0), np.full(300, 60.0), np.full(300, 12.0)]
    for method in ("rk4", "fixed_step_euler"):
        trace = integrate(maf, 2500.0, 30.0, [params], step_s=0.00128, method=method)
        ok = consistency(trace)
        assert ok.equation_residual_rel[0] < 1e-12, method
        assert ok.breathing_excess[0] <= 1.0, method
        assert not ok.nonphysical.any()
    trace = integrate(maf, 2500.0, 30.0, [params], step_s=0.00128, method="rk4")
    # Outflow x1.7: integrated with 1.7x the breathing, reported as the law.
    greedy = dataclasses.replace(params, volumetric_efficiency=1.7 * params.volumetric_efficiency)
    drew_more = integrate(maf, 2500.0, 30.0, [greedy], step_s=0.00128, method="rk4")
    mutated = consistency(dataclasses.replace(drew_more, params=(params,)))
    assert mutated.equation_residual_rel[0] > 1e-3
    assert mutated.breathing_excess[0] > 10.0
    # Energy rate x0.6: every energy increment booked at 0.6.
    e0 = trace.energy_j[0]
    short = dataclasses.replace(
        trace,
        energy_j=e0 + 0.6 * (trace.energy_j - e0),
        final_energy_j=e0 + 0.6 * (trace.final_energy_j - e0),
    )
    assert consistency(short).equation_residual_rel[0] > 1e-6
    # Reading MAF as the cylinder charge through a tip-in breaks the law.
    as_maf = dataclasses.replace(trace, cylinder_gps=trace.inflow_gps)
    assert consistency(as_maf).breathing_excess[0] > 10.0
    # One nonphysical sample cannot switch the check off for the rest: 1.3x
    # the law plus a negative mass at step 3 is still inconsistent, and the
    # bad step is named.
    hungry = dataclasses.replace(params, volumetric_efficiency=1.3 * params.volumetric_efficiency)
    over = integrate(maf, 2500.0, 30.0, [hungry], step_s=0.00128, method="rk4")
    mass = over.mass_g.copy()
    mass[3] = -1.0
    broken = consistency(dataclasses.replace(over, params=(params,), mass_g=mass))
    assert broken.nonphysical[3, 0] and broken.nonphysical.sum() == 1
    assert broken.equation_residual_rel[0] > 1e-3
    assert broken.breathing_excess[0] > 10.0


def test_a_nonphysical_sample_does_not_hide_an_inconsistent_replay(
    kit: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verifier's repro: breathe at 1.3x the law with one negative-mass
    step at k = 3. The replay used to accept it (residual 0.34, excess 8e7)."""
    import src.analysis.engine_dynamics as ed

    contract, manifold, fuel = kit
    params = resolve_manifold(manifold, fuel)
    real = ed.integrate

    def mutated(inflow: Any, rpm: Any, iat: Any, plist: Any, **kwargs: Any) -> Any:
        (p,) = plist
        hungry = dataclasses.replace(p, volumetric_efficiency=1.3 * p.volumetric_efficiency)
        trace = real(inflow, rpm, iat, [hungry], **kwargs)
        mass = trace.mass_g.copy()
        mass[3] = -1.0
        return dataclasses.replace(trace, params=(p,), mass_g=mass)

    monkeypatch.setattr(ed, "integrate", mutated)
    times, values = _replay_inputs(maf=20.0, rpm=2000.0)
    with pytest.raises(SimulationRefusalError, match="integration_inconsistent"):
        replay_manifold(
            contract,
            HW,
            params,
            times_s=times,
            values=values,
            convergence=_passing_stub(contract),
        )


def test_standing_reads_a_report_only_for_the_contracts_own_step(kit: Any) -> None:
    contract, _, _ = kit
    sub = contract.subsystem("manifold_breathing")
    stub = _passing_stub(contract)
    assert subsystem_standing(
        contract, sub, profile_dir=PROFILE, convergence=stub
    ).numerically_verified
    for other, reason in (
        (dataclasses.replace(stub, step_s=0.00064), "numerics_unverified"),
        (dataclasses.replace(stub, method="fixed_step_euler"), "numerics_unverified"),
        (dataclasses.replace(stub, cases=()), "numerics_unconverged"),
    ):
        st = subsystem_standing(contract, sub, profile_dir=PROFILE, convergence=other)
        assert st.numerically_verified is False
        assert f"{reason}:manifold_breathing" in st.reasons


# -- numerics: the contract's solver step is established, not assumed ----------------------


def test_the_contract_solver_converges_at_every_applicability_corner(
    kit: Any, study: ConvergenceReport
) -> None:
    contract, _, _ = kit
    assert study.method == contract.solver.method == "rk4"
    assert study.step_s == pytest.approx(0.00128)
    assert study.passed, study.to_dict()["failed"]
    assert len(study.cases) == 18  # 9 parameter cases x 2 rpm corners
    summary = study.to_dict()
    lo, hi = summary["observed_order_range"]
    assert 3.85 <= lo <= hi <= 4.15
    assert summary["worst_rpm"] == 6500.0
    assert summary["worst_flow_error"][0] < 1e-5
    assert summary["max_equation_residual_rel"] < 1e-12
    assert summary["max_breathing_excess"] <= 1.0


def test_the_refinement_study_can_fail_euler_at_the_same_step(kit: Any) -> None:
    contract, manifold, fuel = kit
    report = convergence_study(contract, manifold, fuel, method="fixed_step_euler")
    summary = report.to_dict()
    assert not report.passed
    # Converging at first order, but too coarse at the high-rpm corners.
    assert 0.95 <= summary["observed_order_range"][0] <= summary["observed_order_range"][1] <= 1.15
    assert all(":rpm=6500" in case for case in summary["failed"])
    assert summary["worst_flow_error"][0] > 0.05
    # Against the rk4 contract this report is of another method; against a
    # contract that still solved with Euler it is that contract's, and failed.
    standing = subsystem_standing(
        contract, contract.subsystem("manifold_breathing"), profile_dir=PROFILE, convergence=report
    )
    assert standing.numerically_verified is False
    assert "numerics_unverified:manifold_breathing" in standing.reasons
    raw = _raw()
    raw["solver"]["method"] = "fixed_step_euler"
    euler = SimContract.model_validate(raw)
    standing = subsystem_standing(
        euler, euler.subsystem("manifold_breathing"), profile_dir=PROFILE, convergence=report
    )
    assert standing.numerically_verified is False
    assert "numerics_unconverged:manifold_breathing" in standing.reasons


# -- replay: bounded, never clipped, rpm prescribed ------------------------------------------


def _replay_inputs(maf: float, rpm: float) -> tuple[dict[str, Any], dict[str, Any]]:
    t = np.arange(0.0, 2.0, 0.25)
    times = {q: t for q in ("mass_air_flow", "engine_speed", "intake_air_temperature")}
    times["barometric_pressure"] = t
    values = {
        "mass_air_flow": np.r_[np.full(4, maf / 4), np.full(4, maf)],
        "engine_speed": np.full(len(t), rpm),
        "intake_air_temperature": np.full(len(t), 30.0),
        "barometric_pressure": np.full(len(t), 80.0),
    }
    return times, values


def test_replay_refuses_outside_its_envelope_and_never_clips_above_ambient(kit: Any) -> None:
    contract, manifold, fuel = kit
    params = resolve_manifold(manifold, fuel)
    verified = _passing_stub(contract)
    times, values = _replay_inputs(maf=20.0, rpm=2000.0)
    result = replay_manifold(
        contract, HW, params, times_s=times, values=values, convergence=verified
    )
    assert not result.refused.any()
    assert result.prescribed == ("engine_speed", "mass_air_flow")
    assert "not a prediction of speed or acceleration" in result.labels["engine_speed"]
    # M01.19: MAF is held across 0.25 s reads, so the result resolves the
    # read gap, not the 60 ms engine cycle, and says why.
    assert np.allclose(result.cycle_period_s, 120.0 / 2000.0)
    assert np.allclose(result.maf_hold_gap_s, 0.25)
    assert np.allclose(result.resolved_period_s, 0.25)
    assert "zero-order held" in result.limitations[0]
    assert result.consistency.equation_residual_rel[0] < 1e-12
    assert result.consistency.breathing_excess[0] <= 1.0
    assert result.step_s == contract_step_s(contract)
    assert "manifold_volume_unmeasured" in result.effects
    # Charge fraction above the working VE: the steady manifold would sit
    # above ambient. Those samples are refused, not clipped to baro.
    fill = 80.0 * 1000 / (287.05 * 303.15) * 3.954 * 2000.0 / 120.0
    times, values = _replay_inputs(maf=0.9 * fill, rpm=2000.0)
    result = replay_manifold(
        contract, HW, params, times_s=times, values=values, convergence=verified
    )
    assert result.refused.any()
    assert np.isnan(result.map_kpa[result.refused]).all()
    assert result.refusal_reasons() == {"manifold_above_ambient": int(result.refused.sum())}
    times, values = _replay_inputs(maf=5.0, rpm=300.0)
    with pytest.raises(SimulationRefusalError, match="outside_applicability.*engine_speed"):
        replay_manifold(contract, HW, params, times_s=times, values=values, convergence=verified)
    times, values = _replay_inputs(maf=20.0, rpm=2000.0)
    with pytest.raises(SimulationRefusalError, match="new hardware configuration"):
        replay_manifold(
            contract, "supercharged", params, times_s=times, values=values, convergence=verified
        )


def test_the_held_boundary_states_the_read_gap_it_spans() -> None:
    """hold_on_grid's lag is one read gap at most; hold_gap_on_grid names it
    per grid time (the last read: the gap before it; NaN before the first)."""
    reads = np.array([0.0, 0.1, 0.35, 0.4])
    grid = np.array([-0.05, 0.0, 0.05, 0.2, 0.39, 0.5])
    held = hold_on_grid(reads, np.array([1.0, 2.0, 3.0, 4.0]), grid)
    gaps = hold_gap_on_grid(reads, grid)
    assert np.isnan(held[0]) and np.isnan(gaps[0])
    assert held[1:].tolist() == [1.0, 1.0, 2.0, 3.0, 4.0]
    assert gaps[1:] == pytest.approx([0.1, 0.1, 0.25, 0.05, 0.05])
    assert np.isnan(hold_gap_on_grid([1.0], [1.0, 2.0])).all()


def test_a_coarse_step_or_an_unverified_study_is_refused(kit: Any) -> None:
    """The verifier's repro (2 L, VE 1.0, 6500 rpm, MAF 40 -> 120 g/s) gave
    -3.9e6 kPa at a 20 ms step. The step is now the contract's, and only with a
    passing study of exactly that step and method."""
    contract, manifold, fuel = kit
    params = dataclasses.replace(
        resolve_manifold(manifold, fuel), volume_l=2.0, volumetric_efficiency=1.0
    )
    t = np.arange(0.0, 2.0, 0.25)
    times = {
        q: t
        for q in ("mass_air_flow", "engine_speed", "intake_air_temperature", "barometric_pressure")
    }
    values = {
        "mass_air_flow": np.r_[np.full(4, 40.0), np.full(4, 120.0)],
        "engine_speed": np.full(len(t), 6500.0),
        "intake_air_temperature": np.full(len(t), 30.0),
        "barometric_pressure": np.full(len(t), 80.0),
    }
    stub = _passing_stub(contract)

    def run(c: SimContract, report: ConvergenceReport) -> Any:
        return replay_manifold(c, HW, params, times_s=times, values=values, convergence=report)

    for other in (
        dataclasses.replace(stub, step_s=0.02),
        dataclasses.replace(stub, method="fixed_step_euler"),
    ):
        with pytest.raises(SimulationRefusalError, match="numerics_unverified"):
            run(contract, other)
    for failing in (_passing_stub(contract, passed=False), dataclasses.replace(stub, cases=())):
        with pytest.raises(SimulationRefusalError, match="numerics_unconverged"):
            run(contract, failing)
    # A contract whose solver step is one whole ECU tick fails its own study,
    # so its replay is refused.
    raw = _raw()
    next(c for c in raw["clocks"] if c["id"] == raw["solver"]["clock"])["period_s"] = 0.01024
    coarse = SimContract.model_validate(raw)
    report = convergence_study(coarse, manifold, fuel)
    assert not report.passed
    with pytest.raises(SimulationRefusalError, match="numerics_unconverged"):
        run(coarse, report)
    # On the contract's own step the same boundary is finite and physical.
    result = run(contract, stub)
    assert not result.refused.any()
    assert np.all(np.isfinite(result.map_kpa)) and np.nanmin(result.map_kpa) > 0
    # The 20 ms Euler run the verifier found: its states are named nonphysical.
    held = np.r_[np.full(50, 40.0), np.full(50, 120.0)]
    blown = integrate(held, 6500.0, 30.0, [params], step_s=0.02, method="fixed_step_euler")
    assert consistency(blown).nonphysical.any()


def test_the_fuel_plants_own_map_is_a_declared_exception(kit: Any) -> None:
    """fuel-mv-1 (frozen) computes MAP itself in plant replay, capped; the
    contract says so, where the two differ, and who owes the reconciliation.
    fuel-mv-2 computes it too, but refuses above ambient as the stage does:
    its entry is reconciled, and the owed reason is fuel-mv-1's alone."""
    contract, _, _ = kit
    assert check_internal_models(contract) == []
    assert check_internal_models(contract, PROFILE) == []
    entries = {
        tuple(im.plant_versions): im for im in contract.subsystem("fuel_delivery").internal_models
    }
    assert set(entries) == {("fuel-mv-1",), ("fuel-mv-2",), ("fuel-mv-3",), ("fuel-mv-4",)}
    # fuel-mv-3 (load-dependent VE) is reconciled too; its fit is the frozen
    # baseline's (check_internal_models above compares the bounds).
    mv3 = entries[("fuel-mv-3",)]
    assert mv3.reconciled_by and mv3.invariants == ["manifold_at_or_below_ambient"]
    assert [f.parameter for f in mv3.parameter_fits] == ["volumetric_efficiency"]
    owed, reconciled = entries[("fuel-mv-1",)], entries[("fuel-mv-2",)]
    for im in (owed, reconciled):
        assert (im.quantity, im.owner) == ("manifold_pressure", "manifold_breathing")
    # fuel-mv-1, the version the contract runs, also computes an unstated MAP
    # in the paired comparison (E08.3: a design point at the plant's manifold model).
    assert owed.modes == ["plant_replay", "conditional_rom_comparison"]
    # fuel-mv-2 is the ROM-edit simulator's plant (E08.11), which the paired
    # comparison admits beside fuel-mv-1: it computes the unstated MAP there too.
    assert reconciled.modes == ["plant_replay", "conditional_rom_comparison"]
    assert contract.admitted_plant_versions(contract.mode("conditional_rom_comparison")) == [
        "fuel-mv-1",
        "fuel-mv-2",
    ]
    assert "caps MAP at baro" in owed.differs and owed.owed_by and "plant_version" in owed.owed_by
    assert owed.reconciled_by is None and owed.invariants == []
    assert reconciled.owed_by is None and reconciled.reconciled_by
    assert reconciled.invariants == ["manifold_at_or_below_ambient"]
    raw = _raw()
    _sub(raw, "fuel_delivery")["internal_models"] = []
    # A MAP the comparison may leave unstated needs that internal model.
    with pytest.raises(ValidationError, match="may be left unstated, but no internal model"):
        SimContract.model_validate(raw)
    mode = next(m for m in raw["modes"] if m["id"] == "conditional_rom_comparison")
    del mode["roles"]["manifold_pressure"]["unstated"]
    assert check_internal_models(SimContract.model_validate(raw)) == [
        "fuel_delivery: src.analysis.fuel_plant computes manifold_pressure undeclared"
    ]
    raw = _raw()
    _sub(raw, "fuel_delivery")["internal_models"][0]["owner"] = "fuel_rail"
    with pytest.raises(ValidationError, match="internal model of 'manifold_pressure'"):
        SimContract.model_validate(raw)
    st = standings(contract, PROFILE, convergence=_passing_stub(contract))
    owed_reason = "internal_model:manifold_pressure:owed_by_next_plant_version"
    assert owed_reason in st["fuel_delivery"].reasons
    mv2 = standings(
        contract,
        PROFILE,
        convergence=_passing_stub(contract),
        versions={"fuel_delivery": "fuel-mv-2"},
    )["fuel_delivery"]
    assert owed_reason not in mv2.reasons
    # Not validated either: it has never been scored held out.
    assert not mv2.validated
    assert (
        "plant_not_qualified: baseline na-stock-2026-10-08.mv2 has no held-out recording "
        "(held_out_pending)"
    ) in mv2.reasons
    with pytest.raises(SimulationRefusalError) as err:
        subsystem_standing(
            contract,
            contract.subsystem("fuel_delivery"),
            profile_dir=PROFILE,
            plant_version="fuel-mv-9",
        )
    assert err.value.reason == "plant_version_undeclared"


def test_the_plants_scale_names_the_maf_curve_it_was_fitted_through(kit: Any) -> None:
    """E09.8: the scale is fitted on the airflow the ECM reported, so it carries
    that ROM's MAF curve error. The contract says so for every plant version,
    and each statement is checked against the frozen fit, never only typed."""
    contract, _, _ = kit
    sub = contract.subsystem("fuel_delivery")
    assert [f.plant_versions for f in sub.parameter_fits] == [
        ["fuel-mv-1", "fuel-mv-2", "fuel-mv-3"],
        ["fuel-mv-4"],
    ]
    for fit in sub.parameter_fits:
        assert fit.parameter == "stoich_air_per_open_ms" and fit.kind == "log_fit"
        assert "maf_transfer_bias" in fit.inherits and "mass_air_flow" in fit.identified_from
    wrong: list[tuple[dict[str, Any], str]] = [
        ({"parameter": "volumetric_efficiency"}, "has no frozen volumetric_efficiency"),
        ({"fitted_on": ["_capture-tuning-2026-09-21T223734"]}, "other recordings"),
    ]
    for change, said in wrong:
        raw = _raw()
        _sub(raw, "fuel_delivery")["parameter_fits"][0].update(change)
        problems = check_internal_models(SimContract.model_validate(raw), PROFILE)
        assert problems and any(said in p for p in problems), problems
    raw = _raw()
    _sub(raw, "fuel_delivery")["parameter_fits"][1]["plant_versions"] = ["fuel-mv-1"]
    with pytest.raises(ValidationError, match="fuel-mv-1"):
        SimContract.model_validate(raw)
    raw = _raw()
    _sub(raw, "fuel_delivery")["parameter_fits"][1]["plant_versions"] = ["fuel-mv-9"]
    with pytest.raises(ValidationError, match="undeclared plant versions"):
        SimContract.model_validate(raw)
    raw = _raw()
    dropped = _sub(raw, "fuel_delivery")["parameter_fits"].pop()["plant_versions"]
    with pytest.raises(ValidationError, match="no parameter fit for plant versions") as unfitted:
        SimContract.model_validate(raw)
    assert all(version in str(unfitted.value) for version in dropped)
    raw = _raw()
    del _sub(raw, "fuel_delivery")["parameter_fits"][0]["maf_curve_sha256"]
    with pytest.raises(ValidationError, match="maf_curve_sha256"):
        SimContract.model_validate(raw)


def test_a_reconciliation_is_held_by_the_plant_not_stated(kit: Any) -> None:
    """The contract cannot call a version's MAP reconciled unless that version
    enforces the owner's invariant, nor declare fit bounds other than the
    frozen fit's; every declared version has exactly one entry."""
    raw = _raw()
    mv1 = _sub(raw, "fuel_delivery")["internal_models"][0]
    mv1.update(owed_by=None, reconciled_by="stated", invariants=["manifold_at_or_below_ambient"])
    assert check_internal_models(SimContract.model_validate(raw), PROFILE) == [
        "fuel_delivery: fuel-mv-1's manifold_pressure does not enforce manifold_at_or_below_ambient"
    ]
    raw = _raw()
    _sub(raw, "fuel_delivery")["internal_models"][1]["invariants"] = []
    with pytest.raises(ValidationError, match="does not hold its owner's invariants"):
        SimContract.model_validate(raw)
    raw = _raw()
    _sub(raw, "fuel_delivery")["internal_models"][1]["owed_by"] = "both"
    with pytest.raises(ValidationError, match="exactly one of owed_by"):
        SimContract.model_validate(raw)
    raw = _raw()
    del _sub(raw, "fuel_delivery")["internal_models"][1]
    # The paired comparison admits fuel-mv-2 (E08.11) and leaves MAP unstated,
    # so its MAP model cannot go missing while the mode admits it.
    with pytest.raises(ValidationError, match="no internal model of it is declared for "):
        SimContract.model_validate(raw)
    rom_mode = next(m for m in raw["modes"] if m["id"] == "conditional_rom_comparison")
    rom_mode["plant_versions"] = ["fuel-mv-1"]
    assert check_internal_models(SimContract.model_validate(raw)) == [
        "fuel_delivery: fuel-mv-2 has 0 internal-model entries for manifold_pressure (exactly one)"
    ]
    raw = _raw()
    _sub(raw, "fuel_delivery")["internal_models"][1]["plant_versions"] = ["fuel-mv-9"]
    with pytest.raises(ValidationError, match="does not declare"):
        SimContract.model_validate(raw)
    raw = _raw()
    fit = _sub(raw, "fuel_delivery")["internal_models"][1]["parameter_fits"][0]
    fit["bounds"][1]["minimum"] = 63.0
    assert check_internal_models(SimContract.model_validate(raw), PROFILE) == [
        "fuel_delivery: fuel-mv-2 fit of volumetric_efficiency: contract bounds "
        "{'engine_speed': (500.0, 6500.0), 'barometric_pressure': (63.0, 82.0), "
        "'intake_air_temperature': (23.0, 50.0)}, frozen fit "
        "{'engine_speed': (500.0, 6500.0), 'barometric_pressure': (79.0, 82.0), "
        "'intake_air_temperature': (23.0, 50.0)}"
    ]
    # Dropping the IAT bound from the contract is a mismatch too.
    raw = _raw()
    fit = _sub(raw, "fuel_delivery")["internal_models"][1]["parameter_fits"][0]
    fit["bounds"] = [b for b in fit["bounds"] if b["quantity"] != "intake_air_temperature"]
    assert len(check_internal_models(SimContract.model_validate(raw), PROFILE)) == 1


def test_the_ve_fit_names_the_maf_error_it_carries(kit: Any) -> None:
    """A VE fitted from MAF is a log fit that inherits MAF's transfer error;
    it cannot be declared without naming an unresolved error it carries, nor
    as anything but a log fit."""
    contract, _, _ = kit
    (fit,) = contract.subsystem("fuel_delivery").internal_models[1].parameter_fits
    assert fit.kind == "log_fit" and fit.inherits == ["maf_transfer_bias"]
    assert "mass_air_flow" in fit.identified_from
    assert "Not an independent VE measurement" in fit.evidence
    raw = _raw()
    _sub(raw, "fuel_delivery")["internal_models"][1]["parameter_fits"][0]["inherits"] = []
    with pytest.raises(ValidationError, match="inherits"):
        SimContract.model_validate(raw)
    raw = _raw()
    _sub(raw, "fuel_delivery")["internal_models"][1]["parameter_fits"][0]["inherits"] = [
        "displacement"
    ]
    with pytest.raises(ValidationError, match="a known parameter"):
        SimContract.model_validate(raw)
    raw = _raw()
    _sub(raw, "fuel_delivery")["internal_models"][1]["parameter_fits"][0]["kind"] = "measurement"
    with pytest.raises(ValidationError):
        SimContract.model_validate(raw)


def test_the_map_sensor_is_planned_with_the_supercharger_and_still_unavailable(
    kit: Any,
) -> None:
    """Operator decision 2026-10-08: no MAP sensor before the supercharger
    build. Planned is not available: every stage that needs it still says so."""
    contract, _, _ = kit
    needing = [
        (s.id, m)
        for s in contract.subsystems
        for m in s.required_measurements
        if m.id == "map_sensor"
    ]
    assert {sid for sid, _ in needing} == {
        "fuel_delivery",
        "manifold_breathing",
        "throttle_flow",
        "torque_production",
    }
    for _, m in needing:
        assert m.status == "planned" and m.plan is not None
        assert (m.plan.decided_on, m.plan.decided_by) == ("2026-10-08", "operator")
        assert "supercharger" in m.plan.arrives_with
    (ref,) = [
        r for r in contract.subsystem("manifold_breathing").references if r.id == "map_sensor"
    ]
    assert ref.status == "requires_measurement"
    st = standings(contract, PROFILE, convergence=_passing_stub(contract))
    assert "requires_measurement:map_sensor" in st["manifold_breathing"].reasons
    assert not st["manifold_breathing"].validated
    raw = _raw()
    _sub(raw, "throttle_flow")["required_measurements"][0]["plan"] = None
    with pytest.raises(ValidationError, match="planned measurement names its plan"):
        SimContract.model_validate(raw)
    raw = _raw()
    _sub(raw, "manifold_breathing")["required_measurements"][1]["plan"] = dict(
        _sub(raw, "throttle_flow")["required_measurements"][0]["plan"]
    )
    with pytest.raises(ValidationError, match="planned measurement names its plan"):
        SimContract.model_validate(raw)


# -- validation: independent references only ----------------------------------------------


def test_bfs_and_the_ambient_ve_cannot_validate_a_manifold_driven_by_maf(kit: Any) -> None:
    contract, _, _ = kit
    sub = contract.subsystem("manifold_breathing")
    refs = {r.id: r for r in sub.references}
    assert any(
        r.startswith("reference_not_independent:bfs_air_charge:") and "mass_air_flow" in r
        for r in check_reference(contract, sub, refs["bfs_air_charge"])
    )
    assert any(
        r.startswith("reference_not_independent:ve_ambient:") and "mass_air_flow" in r
        for r in check_reference(contract, sub, refs["ve_ambient"])
    )
    # A MAP sensor would be independent; it does not exist yet.
    assert check_reference(contract, sub, refs["map_sensor"]) == [
        "reference_requires_measurement:map_sensor:map_sensor"
    ]


def test_torque_is_never_calibrated_against_the_fuel_energy_estimate(kit: Any) -> None:
    contract, _, _ = kit
    sub = contract.subsystem("torque_production")
    refs = {r.id: r for r in sub.references}
    fuel_ref = check_reference(contract, sub, refs["fuel_energy_torque"])
    assert len(fuel_ref) == 1 and fuel_ref[0].startswith(
        "reference_not_independent:fuel_energy_torque:"
    )
    assert {"mass_air_flow", "delivered_lambda"} <= set(fuel_ref[0].split(":")[2].split(","))
    # Even marked available it stays refused: the refusal is the lineage.
    raw = _raw()
    for ref in _sub(raw, "torque_production")["references"]:
        if ref["id"] == "h07_wheel_torque":
            ref["status"], ref["requires"] = "available", None
    mutated = SimContract.model_validate(raw)
    sub2 = mutated.subsystem("torque_production")
    refs2 = {r.id: r for r in sub2.references}
    # H07's road-dyno torque shares only the declared rpm index: independent
    # once H07 validates it.
    assert check_reference(mutated, sub2, refs2["h07_wheel_torque"]) == []
    assert check_reference(mutated, sub2, refs2["fuel_energy_torque"]) == fuel_ref
    assert check_reference(contract, sub, refs["h07_wheel_torque"]) == [
        "reference_not_validated:h07_wheel_torque:h07_na_baseline"
    ]


def test_the_manifold_is_built_and_converged_but_not_validated(kit: Any) -> None:
    contract, _, _ = kit
    st = standings(contract, PROFILE, convergence=_passing_stub(contract))
    manifold = st["manifold_breathing"]
    assert manifold.built and manifold.numerically_verified and not manifold.validated
    assert "requires_measurement:map_sensor" in manifold.reasons
    assert "no_passing_validation:manifold_breathing" in manifold.reasons
    # The fuel stage reads its own recorded held-out verdicts (E07.3: fail).
    assert not st["fuel_delivery"].validated
    assert any(r.startswith("plant_not_qualified") for r in st["fuel_delivery"].reasons)
    assert not any(s.validated for s in st.values())
    assert "manifold_breathing" in rollout_blockers(contract, st)


def test_only_a_pass_against_an_available_independent_reference_validates() -> None:
    raw = _raw()
    study = _passing_stub(SimContract.model_validate(_raw()))
    sub = _sub(raw, "manifold_breathing")
    sub["validations"] = [
        {
            "reference": "bfs_air_charge",
            "recordings": ["_capture-x-2026-11-01T120000"],
            "verdict": "pass",
            "scored_on": "2026-11-01",
            "evidence": "agrees with the ECU's own filter",
        }
    ]
    contract = SimContract.model_validate(raw)
    st = subsystem_standing(
        contract, contract.subsystem("manifold_breathing"), profile_dir=PROFILE, convergence=study
    )
    assert not st.validated  # a circular reference cannot validate
    for ref in sub["references"]:
        if ref["id"] == "map_sensor":
            ref["status"], ref["requires"] = "available", None
    for m in sub["required_measurements"]:
        m["status"] = "available"
        m.pop("plan", None)
    # One measurement is one fact: the sensor arrives for every stage naming it.
    for other in raw["subsystems"]:
        for m in other["required_measurements"]:
            if m["id"] == "map_sensor":
                m["status"] = "available"
                m.pop("plan", None)
    sub["validations"][0]["reference"] = "map_sensor"
    contract = SimContract.model_validate(raw)
    st = subsystem_standing(
        contract, contract.subsystem("manifold_breathing"), profile_dir=PROFILE, convergence=study
    )
    assert st.validated and st.reasons == ()
    sub["validations"][0]["verdict"] = "fail"
    contract = SimContract.model_validate(raw)
    st = subsystem_standing(
        contract, contract.subsystem("manifold_breathing"), profile_dir=PROFILE, convergence=study
    )
    assert not st.validated


# -- claims ------------------------------------------------------------------------------


def test_prescribed_rpm_is_never_an_acceleration_prediction(kit: Any) -> None:
    contract, _, _ = kit
    every_stage_validated = _all_validated(contract)
    for mode in ("plant_replay", "conditional_rom_comparison"):
        reasons = claim_refusals(contract, every_stage_validated, mode, "acceleration")
        assert reasons and reasons[0].startswith("prescribed_rpm_not_acceleration"), mode
        with pytest.raises(SimulationRefusalError, match="prescribed_rpm_not_acceleration"):
            require_claim(contract, every_stage_validated, mode, "acceleration")
    # A rollout computes speed: it may claim acceleration only once every
    # stage upstream of speed is validated.
    assert claim_refusals(contract, every_stage_validated, "coupled_rollout", "acceleration") == []
    unvalidated = {
        k: dataclasses.replace(v, validated=False) for k, v in every_stage_validated.items()
    }
    reasons = claim_refusals(contract, unvalidated, "coupled_rollout", "acceleration")
    assert "subsystem_not_validated:rotational_dynamics" in reasons
    assert "subsystem_not_validated:manifold_breathing" in reasons


def test_spark_edits_cannot_produce_qualified_power_or_knock(kit: Any) -> None:
    contract, _, _ = kit
    ok = _all_validated(contract)
    for claim in ("power", "torque"):
        reasons = claim_refusals(contract, ok, "coupled_rollout", claim, changed_controls=["spark"])
        assert reasons and reasons[0].startswith("spark_response_unmeasured"), claim
        assert "controlled_spark_sweep" in reasons[0]
    assert claim_refusals(contract, ok, "coupled_rollout", "knock")[0].startswith(
        "knock_unmodelled"
    )
    assert claim_refusals(contract, ok, "coupled_rollout", "knock", changed_controls=["spark"])[
        0
    ].startswith("knock_unmodelled")
    # In a rollout speed is computed, so a torque claim also rests on the
    # inertia stage; where rpm is prescribed torque is not computed at all.
    reasons = claim_refusals(
        contract,
        {
            **ok,
            "rotational_dynamics": dataclasses.replace(ok["rotational_dynamics"], validated=False),
        },
        "coupled_rollout",
        "torque",
    )
    assert reasons == ["subsystem_not_validated:rotational_dynamics"]
    assert claim_refusals(contract, ok, "plant_replay", "torque")[0].startswith(
        "engine_torque_not_computed"
    )
    # With a controlled sweep available, the spark refusal goes; knock does not.
    raw = _raw()
    for m in _sub(raw, "torque_production")["required_measurements"]:
        if m["id"] == "controlled_spark_sweep":
            m["status"] = "available"
    swept = SimContract.model_validate(raw)
    assert claim_refusals(swept, ok, "coupled_rollout", "power", changed_controls=["spark"]) == []
    assert claim_refusals(swept, ok, "coupled_rollout", "knock", changed_controls=["spark"])
    with pytest.raises(SimulationRefusalError, match="claim_undeclared"):
        claim_refusals(contract, ok, "coupled_rollout", "economy")


def test_a_standing_reads_the_profile_only_where_it_must(kit: Any) -> None:
    """E07.5 stage 4 (2026-10-17): the torque stage's standing comes from the
    contract alone; the fuel stage's from a qualification the caller holds (of
    the version asked about); a stage that runs a study refuses without the
    profile rather than guessing."""
    contract, _, fuel = kit
    torque = subsystem_standing(contract, contract.subsystem("torque_production"))
    assert torque.built and not torque.validated and torque.numerically_verified is None
    q = plant_qualification(fuel)
    held = subsystem_standing(contract, contract.subsystem("fuel_delivery"), qualification=q)
    read = subsystem_standing(contract, contract.subsystem("fuel_delivery"), profile_dir=PROFILE)
    assert held == read
    other = plant_qualification(load_fuel_plant(PROFILE, "fuel-mv-2")[0])
    with pytest.raises(SimulationRefusalError, match="plant_version_mismatch"):
        subsystem_standing(contract, contract.subsystem("fuel_delivery"), qualification=other)
    for sub_id in ("fuel_delivery", "manifold_breathing"):
        with pytest.raises(SimulationRefusalError, match="profile_required"):
            subsystem_standing(contract, contract.subsystem(sub_id))
    # The chain a claim rests on: the ROM comparison computes lambda, not speed.
    chain = [s.id for s in claim_chain(contract, "conditional_rom_comparison", "power")]
    assert chain == ["torque_production", "fuel_delivery"]
    assert claim_chain(contract, "coupled_rollout", "knock") == []
    assert "actuator_response" in [s.id for s in claim_chain(contract, "coupled_rollout", "torque")]


# -- the corpus bound ------------------------------------------------------------------------


def test_the_breathing_bound_counts_where_the_shared_ve_is_contradicted(kit: Any) -> None:
    _, _, fuel = kit
    rpm = np.array([800.0, 2500.0, 4500.0, 4500.0, 300.0])
    fill = 80.0 * 1000 / (287.05 * 303.15) * fuel.geometry.displacement_l * rpm / 120.0
    cf_wanted = np.array([0.15, 0.5, 0.85, 1.2, 0.2])
    frame = pd.DataFrame(
        {
            "maf_gps": cf_wanted * fill,
            "rpm": rpm,
            "iat_c": 30.0,
            "baro_kpa": 80.0,
            "coolant_c": [90.0, 90.0, 90.0, 90.0, 90.0],
            "session": "_sim-test",
        }
    )
    frame["charge_fraction"] = charge_fraction(
        frame["maf_gps"], frame["rpm"], frame["iat_c"], frame["baro_kpa"], fuel.geometry
    )
    assert np.allclose(frame["charge_fraction"], cf_wanted)
    out = breathing_bound(frame, fuel)
    assert out["states"]["eligible"] == 4  # 300 rpm is outside the envelope
    assert out["all"]["above_working_ve"] == 2
    assert out["all"]["above_one"] == 1
    assert out["by_rpm_band"]["4000-5000"]["n"] == 2
