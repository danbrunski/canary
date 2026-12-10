"""E09.11: fuel-mv-4, the plant's structure (purge, MAF transfer, Ts, pairing).

The declaration is checked to be frozen and never scored beside fuel-mv-1..3;
each structural term is checked on its limiting cases (the purge vapour
factor, the MAF transfer error's one surviving path); each sample rule on the
committed slice (the pairing leak's own read, Ts from PID 0x42 only, purging
and short-pulse reads named); and the held-out evaluation refuses, before any
lambda error exists, a held-out set too thin to reach its declared regions.
Nothing here fits the truck: the frozen baseline is pinned by hash.
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from src.analysis import fuel_plant
from src.analysis.fuel_plant import (
    MAF_TRANSFER_PARAMETER,
    PURGE_FRACTION_PARAMETER,
    FuelPlantProfile,
    FuelPlantRefusalError,
    PlantInputs,
    load_b06,
    load_fuel_plant,
    plant_files,
    plant_qualification,
    predict,
    purge_vapour_factor,
    resolve_parameters,
    sensitivity_cases,
)
from src.analysis.fuel_plant_eval import (
    build_samples,
    calibration_from_image,
    evaluate,
    held_out_coverage,
    purge_coverage,
    stft_residual_corr,
)
from src.preprocessing.loader import read_session
from src.yaml_load import load_yaml

PROFILE = Path("data/nissan-xterra-2008")
MV4 = "fuel-mv-4"
MV4_FILE = "fuel_plant_mv4.yaml"
FIXTURE = Path("tests/fixtures/fuel_plant/_capture-tuning-2026-09-23T142926")
ROOT = FIXTURE.parent
#: E07.3's pairing leak: DID round 3047 on 09-23T142926, an idle pulse paired
#: with a same-round MAF read 85 ms into a launch.
LEAK_PULSE_MS, LEAK_MAF_GPS = 2.12, 31.71


def _raw() -> dict[str, Any]:
    raw: dict[str, Any] = load_yaml((PROFILE / MV4_FILE).read_text())
    return raw


def fuel_plant_raw(name: str) -> dict[str, Any]:
    raw: dict[str, Any] = load_yaml((PROFILE / name).read_text())
    return raw


def _mv4() -> FuelPlantProfile:
    return load_fuel_plant(PROFILE, MV4)[0]


def _inputs(**over: Any) -> PlantInputs:
    base: dict[str, Any] = dict(
        pulse_ms=np.array([2.2, 4.0]),
        ecu_dead_time_ms=np.array([0.5, 0.5]),
        rpm=np.array([760.0, 2500.0]),
        maf_gps=np.array([3.5, 30.0]),
        baro_kpa=np.array([81.0, 81.0]),
        iat_c=np.array([30.0, 30.0]),
        rail_kpa=np.array([np.nan, np.nan]),
        purge_alpha=np.array([1.0, 1.0]),
    )
    base.update(over)
    return PlantInputs(**base)


def test_fuel_mv_4_is_frozen_never_scored_and_names_what_was_never_captured() -> None:
    assert {v: f.name for v, f in plant_files(PROFILE).items()}[MV4] == MV4_FILE
    mv4 = _mv4()
    assert mv4.baseline is not None and mv4.baseline.frozen
    # Re-declared on the post-pump build 2026-12-10 (operator: the pump is a new
    # hardware configuration); before, on na_stock_injectors_2026_10, a77e46eb.
    assert mv4.hardware_configuration == "na_stock_injectors_aeromotive_pump_2026_10"
    assert mv4.baseline.sha256() == (
        "ccc2d989f5ced13e965436a4a2e2d1294e406d2b5aa8f1cf701e43f655b9e940"
    )
    assert (
        mv4.baseline.fitted_on
        == mv4.split.identification
        == [
            "_capture-tuning-2026-10-26T010515",
            "_capture-tuning-2026-10-26T140411",
        ]
    )
    assert mv4.split.held_out == [
        "_capture-tuning-2026-10-27T154559",
        "_capture-tuning-2026-10-27T160919",
    ]
    # Never scored: the held-out set was too thin to score (3 regions), so
    # nothing was spent and the plant is not qualified.
    assert mv4.spent_held_out == []
    q = plant_qualification(mv4)
    assert not q.qualified and q.reason is not None and "never scored" in q.reason
    # The structure is read, not documented.
    assert (mv4.dead_time_from, mv4.maf_transfer) == ("voltage", "bracketed")
    assert mv4.steady.window_spans_partners and mv4.pulse_chain.short_pulse is not None
    assert mv4.purge is not None and mv4.purge.command_spec == "did:ECM_EVAP_PURGE_CMD"
    assert {PURGE_FRACTION_PARAMETER, MAF_TRANSFER_PARAMETER} <= set(mv4.reads())
    kappa = mv4.registry.get(PURGE_FRACTION_PARAMETER)
    assert kappa.status == "requires_measurement" and kappa.working_assumption is not None
    assert kappa.working_assumption.effect == "purge_fuel_factor_never_captured"
    assert mv4.acceptance.stft_residual_abs_corr_max == 0.3
    assert mv4.acceptance.min_regions == 20 and mv4.acceptance.sample_abs_p90_pct == 8.0
    # Every result rests on the never-captured kappa and the MAF bracket.
    params = resolve_parameters(mv4, load_b06(PROFILE, mv4.delay))
    assert {"purge_fuel_factor_never_captured", "maf_transfer_error_unmeasured"} <= set(
        params.effects
    )
    assert any("Purging reads are not modelled" in t for t in mv4.limitations)


def test_the_purge_vapour_factor_and_its_limiting_cases() -> None:
    alpha = np.array([1.0, 0.9, 0.5, np.nan, 0.0, 1.2])
    f = purge_vapour_factor(alpha, 0.55)
    assert f[0] == 1.0  # purge off: exactly 1 at any kappa
    assert f[1] == pytest.approx(1.0 + 0.55 * 0.1 / 0.9, rel=1e-15)
    assert f[2] == pytest.approx(1.55, rel=1e-15)
    assert np.isnan(f[3:]).all()  # not logged, or not a fraction: no factor
    assert (purge_vapour_factor([0.9], 0.0) == 1.0).all()
    lo, hi = purge_vapour_factor([0.9], 0.3)[0], purge_vapour_factor([0.9], 0.8)[0]
    assert 1.0 < lo < hi
    with pytest.raises(FuelPlantRefusalError) as refused:
        purge_vapour_factor([0.9], 1.2)
    assert refused.value.reason == "kappa_not_a_fraction"


def test_the_plant_applies_the_purge_factor_and_refuses_a_missing_alpha() -> None:
    mv4 = _mv4()
    delay = load_b06(PROFILE, mv4.delay)
    params = resolve_parameters(mv4, delay)
    off = predict(_inputs(), params, mv4.geometry)
    assert np.all(off.extra["purge_vapour_factor"] == 1.0)
    # Purge off moves nothing at either end of kappa's bracket.
    for case in ("lo", "hi"):
        over = sensitivity_cases(mv4, delay)[f"{PURGE_FRACTION_PARAMETER}={case}"]
        other = predict(_inputs(), resolve_parameters(mv4, delay, overrides=over), mv4.geometry)
        assert np.array_equal(other.lambda_delivered, off.lambda_delivered)
    on = predict(_inputs(purge_alpha=np.array([0.9, 0.9])), params, mv4.geometry)
    factor = 1.0 + 0.55 * 0.1 / 0.9
    np.testing.assert_allclose(on.lambda_delivered, off.lambda_delivered / factor, rtol=1e-12)
    with pytest.raises(FuelPlantRefusalError) as refused:
        predict(_inputs(purge_alpha=None), params, mv4.geometry)
    assert refused.value.reason == "purge_input_missing"
    mv3, _ = load_fuel_plant(PROFILE, "fuel-mv-3")
    with pytest.raises(FuelPlantRefusalError) as refused:
        predict(_inputs(), resolve_parameters(mv3, delay), mv3.geometry)
    assert refused.value.reason == "purge_input_unused"


def test_a_constant_maf_bias_moves_only_the_declared_floor() -> None:
    """A MAF gain is absorbed by the lumped scale and by a fitted VE band; at
    the declared floor (idle here) it is the floor scaled by ``1 + b/100``, and
    reaches lambda only through injector dP."""
    mv4 = _mv4()
    delay = load_b06(PROFILE, mv4.delay)
    base = predict(_inputs(), resolve_parameters(mv4, delay), mv4.geometry)
    biased = predict(
        _inputs(),
        resolve_parameters(mv4, delay, overrides={MAF_TRANSFER_PARAMETER: 9.6}),
        mv4.geometry,
    )
    floor = predict(
        _inputs(),
        resolve_parameters(mv4, delay, overrides={"manifold_pressure": 0.7 * 1.096}),
        mv4.geometry,
    )
    # Idle (500-1000 rpm, a floor band): the bias is the scaled floor, to rounding.
    assert biased.map_kpa[0] == pytest.approx(floor.map_kpa[0], rel=1e-12)
    assert biased.map_kpa[0] < base.map_kpa[0]
    assert biased.lambda_delivered[0] / base.lambda_delivered[0] == pytest.approx(
        base.flow_factor[0] / biased.flow_factor[0], rel=1e-12
    )
    # 2500 rpm runs the fitted band: MAP and lambda do not move at all.
    assert biased.map_kpa[1] == base.map_kpa[1]
    assert biased.lambda_delivered[1] == base.lambda_delivered[1]


@pytest.mark.parametrize(
    ("edit", "match"),
    [
        (
            lambda raw: _param(raw, PURGE_FRACTION_PARAMETER).pop("working_assumption"),
            "unidentified until purging reads log alpha",
        ),
        (
            lambda raw: _param(raw, PURGE_FRACTION_PARAMETER)["working_assumption"].update(
                bracket=[0.3, 1.2]
            ),
            "is a fraction",
        ),
        (
            lambda raw: _param(raw, MAF_TRANSFER_PARAMETER).pop("working_assumption"),
            "bracketed MAF transfer error",
        ),
        (
            lambda raw: raw["command_specs"].append("did:ECM_EVAP_PURGE_CMD"),
            "target_as_input",
        ),
    ],
)
def test_kappa_and_the_maf_bias_are_never_claimed_as_values(edit: Any, match: str) -> None:
    raw = copy.deepcopy(_raw())
    edit(raw)
    with pytest.raises(ValidationError, match=match):
        FuelPlantProfile.model_validate(raw)


def _param(raw: dict[str, Any], pid: str) -> dict[str, Any]:
    found: dict[str, Any] = next(p for p in raw["registry"]["parameters"] if p["id"] == pid)
    return found


def _with(profile: FuelPlantProfile, **over: Any) -> FuelPlantProfile:
    """A validated copy of ``profile`` with top-level or ``steady.`` fields set."""
    data = profile.model_dump(mode="python", exclude={"limitations"})
    for key, value in over.items():
        if key.startswith("steady."):
            data["steady"][key.removeprefix("steady.")] = value
        else:
            data[key] = value
    return FuelPlantProfile.model_validate(data)


def test_the_window_runs_through_the_partners_and_closes_the_pairing_leak() -> None:
    mv3, _ = load_fuel_plant(PROFILE, "fuel-mv-3")
    delay = load_b06(PROFILE, mv3.delay)
    old = build_samples(FIXTURE, mv3, delay)
    new = build_samples(FIXTURE, _with(mv3, **{"steady.window_spans_partners": True}), delay)
    leak = (old["pulse_ms"] == LEAK_PULSE_MS) & (old["maf_gps"] == LEAK_MAF_GPS)
    assert leak.sum() == 1
    # The old window ended at the pulse and admitted it; the partner's own
    # time (~0.11 s later) puts the launch inside the span.
    assert old.loc[leak, "state"].item() == "eligible"
    assert new.loc[leak, "state"].item() == "transient"
    assert 0.1 < new.loc[leak, "window_end_s"].item() <= mv3.steady.pair_tolerance_s
    # The window only grows: it never admits a read the old rule refused.
    became = new["state"].to_numpy() == "eligible"
    assert not (became & (old["state"].to_numpy() != "eligible")).any()
    assert (new["window_end_s"] >= 0).all()


def test_ts_comes_from_pid_0x42_only() -> None:
    """The slice has no PID 0x42: fuel-mv-3's rule takes Ts from its fuel-cut
    pulse words; the voltage-only rule leaves every read without a dead time."""
    mv3, _ = load_fuel_plant(PROFILE, "fuel-mv-3")
    delay = load_b06(PROFILE, mv3.delay)
    old = build_samples(FIXTURE, mv3, delay)
    assert set(old["dead_time_source"]) == {"fuel_cut_reads"}
    new = build_samples(FIXTURE, _with(mv3, dead_time_from="voltage"), delay)
    assert set(new["dead_time_source"]) == {"none"}
    assert set(new["state"]) == {"missing_input"}
    # Fuel-cut events (the holdoff) still use the cut reads: only Ts changed.
    assert (old["state"] == "fuel_cut").sum() == 106


def _reads_with_purge(
    purge_on: tuple[float, float] | None, drop: tuple[float, float] | None
) -> tuple[pd.DataFrame, float]:
    """The slice's reads plus DID 0x1110 on every pulse read's round: 0, or
    0x40 (32 %) inside ``purge_on`` (seconds from the first pulse); no purge
    read inside ``drop``."""
    reads = read_session(FIXTURE)
    pulse = reads[reads["channel"] == "DID_1206"].copy()
    t = np.array([json.loads(m)["acquired_at"] for m in pulse["metadata_json"]])
    rel = t - t[0]
    on = (
        np.zeros(len(pulse), dtype=bool)
        if purge_on is None
        else ((rel >= purge_on[0]) & (rel <= purge_on[1]))
    )
    purge = pulse.assign(channel="DID_1110", value_text=np.where(on, "40", "00"))
    if drop is not None:
        purge = purge[~((rel >= drop[0]) & (rel <= drop[1]))]
    return pd.concat([reads, purge], ignore_index=True), float(t[0])


def test_purging_reads_are_named_and_never_scored() -> None:
    mv4 = _mv4()
    purge = mv4.purge
    assert purge is not None
    delay = load_b06(PROFILE, mv4.delay)
    # The slice has no PID 0x42; the cut-read Ts lets the purge rule be seen.
    profile = _with(mv4, dead_time_from="voltage_or_fuel_cut", baseline=None)
    without = build_samples(
        FIXTURE,
        _with(
            profile, purge=None, maf_transfer="inside_scale", registry=_registry_without(profile)
        ),
        delay,
    )
    zero, _ = _reads_with_purge(None, None)
    off = build_samples(zero, profile, delay, name=FIXTURE.name)
    # Purge read 0 throughout: the purge input changes no state.
    assert off["state"].tolist() == without["state"].tolist()
    assert (off["purge_alpha"] == 1.0).all() and not off["purging"].any()
    reads, t0 = _reads_with_purge((200.0, 300.0), (500.0, 560.0))
    got = build_samples(reads, profile, delay, name=FIXTURE.name)
    rel = got["t"].to_numpy() - t0
    # A read at a purge-on read's own time is purging; well after the block, none is.
    window = (rel >= 200.0) & (rel <= 300.0)
    after = (rel > 300.0 + purge.off_holdoff_s + 1.0) & (rel < 500.0)
    assert after.any() and not got.loc[after, "purging"].any()
    assert got.loc[window, "purging"].all()
    assert not (got.loc[window, "state"] == "eligible").any()
    assert (
        got.loc[window & (without["state"] == "eligible").to_numpy(), "state"] == "purging"
    ).all()
    assert (got.loc[window & (without["state"] == "eligible").to_numpy()]).shape[0] > 0
    # alpha was never logged: purging reads carry no factor, and the report
    # says never captured rather than a fitted kappa.
    assert got.loc[window, "purge_alpha"].isna().all()
    report = purge_coverage(got, profile)
    assert report["purging_reads"] == int(got["purging"].sum()) > 0
    assert report["purging_reads_with_alpha"] == 0
    assert report[PURGE_FRACTION_PARAMETER].startswith("never_captured")
    # No purge read near a pulse read: the input is missing, not "off".
    gap = (rel >= 500.0 + purge.command_max_age_s) & (rel <= 560.0 - purge.command_max_age_s)
    assert gap.any() and (got.loc[gap, "state"] == "missing_input").all()


def _registry_without(profile: FuelPlantProfile) -> dict[str, Any]:
    data = profile.registry.model_dump(mode="python")
    data["parameters"] = [p for p in data["parameters"] if p["id"] != PURGE_FRACTION_PARAMETER]
    return data


def test_the_short_pulse_region_is_refused_by_the_decoded_term() -> None:
    mv3, _ = load_fuel_plant(PROFILE, "fuel-mv-3")
    delay = load_b06(PROFILE, mv3.delay)
    reads = read_session(FIXTURE)
    pulse = reads.index[reads["channel"] == "DID_1206"]
    short_rows = pulse[::50]
    reads.loc[short_rows, "value_text"] = "0090"  # 144 counts: the term lifts it to 145
    words = _mv4().pulse_chain.short_pulse
    loose = _with(mv3, **{"steady.min_effective_pulse_ms": 0.0})
    plain = build_samples(reads, loose, delay, name=FIXTURE.name)
    chain = loose.pulse_chain.model_dump(mode="python") | {"short_pulse": words}
    decoded = build_samples(reads, _with(loose, pulse_chain=chain), delay, name=FIXTURE.name)
    # Every DID word at or below 147 counts is lengthened on ZS44A.
    lifted = plain["pulse_ms"].to_numpy() <= 1.475
    assert lifted.sum() >= len(short_rows)
    assert "short_pulse" not in set(plain.loc[lifted, "state"])
    priority = {"not_co_observed", "missing_input", "cold", "fuel_cut", "lambda_rail"}
    expected = ~plain.loc[lifted, "state"].isin(priority | {"post_fuel_cut", "transient"})
    assert (decoded.loc[lifted, "state"][expected] == "short_pulse").all()
    # Every other read is unchanged.
    assert decoded.loc[~lifted, "state"].tolist() == plain.loc[~lifted, "state"].tolist()


def test_a_declared_short_pulse_word_is_checked_against_the_image() -> None:
    chain = _mv4().pulse_chain
    image = bytearray(0x10000)
    for cw in (
        chain.dead_time_base,
        chain.dead_time_slope,
        chain.rail_reference,
        chain.flow_scaler,
        *(chain.short_pulse or ()),
    ):
        image[cw.address : cw.address + cw.width] = cw.value.to_bytes(cw.width, "big")
    calibration_from_image(bytes(image), chain)
    image[0x9122:0x9124] = (15847).to_bytes(2, "big")
    with pytest.raises(FuelPlantRefusalError) as refused:
        calibration_from_image(bytes(image), chain)
    assert refused.value.reason == "calibration_mismatch" and "0x9122" in str(refused.value)


def test_a_held_out_set_too_thin_to_judge_is_refused_before_any_error(tmp_path: Path) -> None:
    """A verdict below min_regions could only be "fail on coverage": the
    evaluation refuses from the states alone, so nothing is spent."""
    for path in [*plant_files(PROFILE).values(), PROFILE / "plant_limitations.yaml"]:
        if path.name != "fuel_plant.yaml":  # fuel-mv-1 spent the slice
            shutil.copy(path, tmp_path / path.name)
    for name in ("lambda_delivery.yaml", "engine_sim_contract.yaml"):
        shutil.copy(PROFILE / name, tmp_path / name)
    raw = _raw()
    # The slice is a stock-pump drive: the scratch plant is declared on that
    # build, with fuel-mv-1's stock-pump identification drives, or the load
    # refuses it (hardware_configuration_mixed, the next test).
    stock = fuel_plant_raw("fuel_plant.yaml")
    raw["hardware_configuration"] = stock["hardware_configuration"]
    raw["baseline"]["hardware_configuration"] = stock["hardware_configuration"]
    raw["split"]["identification"] = stock["split"]["identification"]
    raw["baseline"]["fitted_on"] = stock["split"]["identification"]
    raw["split"]["held_out"] = [FIXTURE.name]
    (tmp_path / MV4_FILE).write_text(json.dumps(raw, default=str))
    profile, _ = load_fuel_plant(tmp_path, MV4)
    delay = load_b06(tmp_path, profile.delay)
    frames = [build_samples(FIXTURE, profile, delay)]
    covered = held_out_coverage(frames, profile, delay)
    assert covered["regions"] == 0 and covered["enough_regions"] is False
    assert covered["states"] == {"missing_input": 1596}  # no PID 0x42, no DID 0x1110
    before = (tmp_path / MV4_FILE).read_bytes()
    with pytest.raises(FuelPlantRefusalError) as refused:
        evaluate(frames, profile, delay, sessions_root=ROOT, profile_dir=tmp_path)
    assert refused.value.reason == "held_out_too_thin"
    assert "min_regions 20" in str(refused.value) and "missing_input" in str(refused.value)
    assert (tmp_path / MV4_FILE).read_bytes() == before


def test_the_stft_bound_is_a_check_only_where_declared() -> None:
    assert stft_residual_corr(np.arange(5.0), -np.arange(5.0))["corr"] == pytest.approx(-1.0)
    assert np.isnan(stft_residual_corr(np.ones(5), np.arange(5.0))["corr"])
    assert np.isnan(stft_residual_corr(np.arange(2.0), np.arange(2.0))["corr"])
    mv1, _ = load_fuel_plant(PROFILE)
    delay = load_b06(PROFILE, mv1.delay)
    frames = [build_samples(FIXTURE, mv1, delay)]
    plain = evaluate(frames, mv1, delay, sessions_root=ROOT, profile_dir=PROFILE)
    assert "stft_residual_abs_corr" not in plain["checks"]
    corr = plain["stft_residual"]["corr"]
    assert plain["stft_residual"]["n"] == 152 and -1.0 < corr < 0.0
    bounded = mv1.model_copy(
        update={
            "acceptance": mv1.acceptance.model_copy(update={"stft_residual_abs_corr_max": 0.05})
        }
    )
    judged = evaluate(frames, bounded, delay, sessions_root=ROOT, profile_dir=PROFILE)
    check = judged["checks"]["stft_residual_abs_corr"]
    assert check == {"value": abs(corr), "bound": 0.05, "pass": False}
    assert judged["verdict"] == "fail"


def test_the_tuning_profile_reads_every_fuel_mv_4_input_but_the_unread_alpha() -> None:
    """fuel-mv-4's never-scored drives come from the ``tuning`` profile (the
    twin profile cannot carry the purge command: tests/test_twin_profile.py).
    It reads every input the plant declares (``channel_roles``; the AEM rail
    is an external sensor) except alpha, which the live-read rule keeps out of
    every profile until a key-on read promotes it (E09.11, operator Q1 =
    log alpha, 2026-12-10). When that read lands this test fails until the
    purge_fuel_factor window is in ``tuning``. Measured on the fake clock
    (2026-12-10): with the window added, alpha is read 0.163 s after the
    pulse DID, past the 0.1 s ``ecu_pair_tolerance_s`` fuel-mv-4 pairs it at,
    and the 4 Hz Mode 01 batch falls from 2.76 to 1.91 Hz."""
    catalog = load_yaml((PROFILE / "capture_profiles.yaml").read_text())
    tuning = next(p for p in catalog["profiles"] if p["name"] == "tuning")
    polled = {f"obd:{p}" for p in tuning["mode01"]}
    polled |= {f"did:{d}" for d in tuning["mode22"]}
    polled |= {f"mem:{m}" for m in tuning["memory"]}
    mv4 = _mv4()
    unread = {s for s in mv4.channel_roles() if not s.startswith("sensor:")} - polled
    assert unread == {"mem:ECM_PURGE_FUEL_FACTOR_B1"}
    dids = load_yaml(Path("data/dids.yaml").read_text())
    alpha = next(m for m in dids["memory"] if m["name"] == "ECM_PURGE_FUEL_FACTOR_B1")
    assert alpha["confidence"] == "hypothesized"
    assert {e["method"] for e in alpha["evidence"]} == {"disassembly"}


def test_every_plant_input_has_a_declared_pairing_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """A capture derived from the plant reads what ``channel_roles`` lists, so
    a spec field without a role is refused rather than silently unread."""
    mv4 = _mv4()
    roles = mv4.channel_roles()
    assert roles["did:ECM_EVAP_PURGE_CMD"] == "context"
    assert roles["mem:ECM_PURGE_FUEL_FACTOR_B1"] == "paired"
    assert set(load_fuel_plant(PROFILE)[0].channel_roles()) < set(roles)
    lacking = {k: v for k, v in fuel_plant.SPEC_ROLES.items() if k != "stft"}
    monkeypatch.setattr(fuel_plant, "SPEC_ROLES", lacking)
    with pytest.raises(FuelPlantRefusalError) as refused:
        mv4.channel_roles()
    assert refused.value.reason == "channel_role_undeclared" and "stft" in str(refused.value)
