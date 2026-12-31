"""One kit type, one ``load_kit``, and each profile file parsed once (R25.4).

``SimKit`` and ``TwinKit`` shared eight fields and a ``RunnerKit`` protocol
existed only to bridge them; three functions were called ``load_kit`` or
``load_*kit``; ``load_sim_kit`` loaded the plant and then loaded it again
(re-reading every ``fuel_plant*.yaml`` and calling ``load_b06`` twice); and
``load_application_model`` (~30 ms, six callers per request) had no cache. The
loaders now go through :func:`src.yaml_load.load_yaml_model`; a file's
``sha256`` is still the hash of its raw bytes, which is what results persist.
"""

from __future__ import annotations

import dataclasses
import hashlib
import shutil
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from src.analysis import engine_dynamics, fuel_plant, paired_scenarios, sim_montecarlo, twin_runner
from src.analysis.ecu_application import MODEL_FILE, load_application_model
from src.analysis.engine_dynamics import MANIFOLD_FILE, load_manifold_plant
from src.analysis.paired_scenarios import SimKit, kit_for_plant, load_kit
from src.analysis.sim_contract import CONTRACT_FILE, SimulationRefusalError, load_contract
from src.analysis.target_phi import TWIN_FILE, load_twin_definition
from src.analysis.twin_runner import TwinKit, load_twin_kit
from src.yaml_load import clear_yaml_model_cache
from tests.rom_fixtures import PROFILE

SIM_PLANT = "fuel-mv-2"


@pytest.fixture(autouse=True)
def _cold_cache() -> None:
    clear_yaml_model_cache()


# -- one kit type --------------------------------------------------------------------------


def test_the_simulators_kit_is_the_runners_kit_and_a_contract() -> None:
    assert issubclass(SimKit, TwinKit)
    own = [f.name for f in dataclasses.fields(SimKit) if f.name not in _names(TwinKit)]
    assert own == [
        "contract",
        "contract_sha256",
        "build_of_image",
        "plant_file",
        "plant_maf_curve",
    ]
    # Never from the profile: cells of a ROM, which the repo does not hold.
    assert load_kit(PROFILE).plant_maf_curve is None
    # Nothing re-declares a TwinKit field, and the bridging protocol is gone.
    assert not hasattr(twin_runner, "RunnerKit")
    assert not hasattr(paired_scenarios, "RunnerKit")


def _names(kit: type) -> set[str]:
    return {f.name for f in dataclasses.fields(kit)}


def test_one_function_runs_either_kit() -> None:
    sim = load_kit(PROFILE)
    twin = load_twin_kit(PROFILE, plant_version=sim.plant.plant_version)
    for name in _names(TwinKit):
        assert getattr(sim, name) == getattr(twin, name), name
    assert isinstance(sim, TwinKit)


def test_the_name_load_kit_means_one_thing() -> None:
    assert not hasattr(engine_dynamics, "load_kit")
    assert callable(engine_dynamics.load_manifold_kit)
    contract, manifold, fuel = engine_dynamics.load_manifold_kit(PROFILE)
    assert (contract.plant_version, fuel.plant_version) == ("fuel-mv-1", "fuel-mv-1")
    assert manifold.parameters


def test_the_old_public_paths_are_the_one_function() -> None:
    assert sim_montecarlo.kit_for_plant is paired_scenarios.kit_for_plant


# -- one plant load ------------------------------------------------------------------------


def _count(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []
    real = getattr(owner, name)

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, spy)
    return calls


def test_the_simulators_kit_loads_its_plant_and_its_delay_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plants = _count(monkeypatch, paired_scenarios, "load_fuel_plant")
    delays_in_kit = _count(monkeypatch, twin_runner, "load_b06")
    delays_swapped = _count(monkeypatch, paired_scenarios, "load_b06")
    loaded = sim_montecarlo.load_sim_kit(PROFILE)
    assert loaded.kit.plant.plant_version == SIM_PLANT
    assert len(plants) == 1 and plants[0][1] == SIM_PLANT
    assert len(delays_in_kit) == 1 and not delays_swapped


def test_a_named_plant_is_the_same_kit_as_swapping_the_plant_into_the_default() -> None:
    named = load_kit(PROFILE, plant_version=SIM_PLANT)
    swapped = kit_for_plant(load_kit(PROFILE), PROFILE, SIM_PLANT)
    assert named.plant_file == swapped.plant_file == f"{PROFILE.name}/fuel_plant_mv2.yaml"
    assert named == swapped
    assert load_kit(PROFILE).plant_file == f"{PROFILE.name}/fuel_plant.yaml"
    assert kit_for_plant(named, PROFILE, None) is named


def test_a_named_plant_must_be_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    real = fuel_plant.load_fuel_plant

    def unfrozen(profile_dir: Path, version: str | None = None) -> Any:
        plant, sha = real(profile_dir, version)
        assert plant.baseline is not None
        baseline = plant.baseline.model_copy(update={"frozen": False})
        return plant.model_copy(update={"baseline": baseline}), sha

    monkeypatch.setattr(paired_scenarios, "load_fuel_plant", unfrozen)
    with pytest.raises(SimulationRefusalError) as caught:
        load_kit(PROFILE, plant_version=SIM_PLANT)
    assert caught.value.reason == "plant_not_frozen"
    assert load_kit(PROFILE).plant.plant_version == "fuel-mv-1"  # the contract's own is not checked


# -- each file parsed once -----------------------------------------------------------------


def test_every_kit_loader_in_a_request_shares_one_parse_of_each_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src import yaml_load

    parsed: list[str] = []
    real = yaml_load._parse

    def spy(path: Path, raw: bytes, model: type) -> Any:
        parsed.append(path.name)
        return real(path, raw, model)

    monkeypatch.setattr(yaml_load, "_parse", spy)
    sim_montecarlo.load_sim_kit(PROFILE)
    sim_montecarlo.load_sim_kit(PROFILE)
    load_kit(PROFILE)
    load_twin_kit(PROFILE, plant_version=SIM_PLANT)
    load_application_model(PROFILE)  # brain_state, twin_identity, rom_maps, plant_validation
    counts = Counter(parsed)
    assert counts[MODEL_FILE] == 1 and counts[CONTRACT_FILE] == 1 and counts[TWIN_FILE] == 1
    assert counts["rom_map.yaml"] == counts["rom_viewer.yaml"] == counts["rom_targets.yaml"] == 1
    # The default plant is read once for load_kit(), mv-2 once for everything else.
    assert counts["fuel_plant.yaml"] == counts["fuel_plant_mv2.yaml"] == 1
    assert max(counts.values()) == 1, counts


def test_a_loader_returns_the_one_shared_instance() -> None:
    assert load_application_model(PROFILE)[0] is load_application_model(PROFILE)[0]
    assert load_contract(PROFILE)[0] is load_contract(PROFILE)[0]
    assert load_twin_definition(PROFILE)[0] is load_twin_definition(PROFILE)[0]
    assert load_kit(PROFILE).model is load_twin_kit(PROFILE, plant_version=SIM_PLANT).model


def test_a_run_does_not_change_the_models_every_caller_shares() -> None:
    """The cache hands one instance to every caller, so a run that edited a
    kit model in place would change the next request's answer."""
    from tests.sim_builders import WOT, build_kit_and_image, mc_template

    names = ("contract", "model", "rom_map", "twin", "viewer", "plant")
    shared = load_kit(PROFILE)
    loaded = {name: getattr(shared, name).model_dump(mode="json") for name in names}
    kit, image = build_kit_and_image()
    before = {name: getattr(kit, name).model_dump(mode="json") for name in names}
    scenario = mc_template(kit, image, bytes(image), points=(WOT,))
    paired_scenarios.run_paired(kit, scenario, image, bytes(image))
    fresh = load_kit(PROFILE)
    for name, dumped in before.items():
        assert getattr(fresh, name).model_dump(mode="json") == loaded[name], name
        assert getattr(kit, name).model_dump(mode="json") == dumped, name


# -- the persisted hash is still the hash of the file's bytes --------------------------------


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_every_hash_a_kit_carries_is_the_sha256_of_the_files_raw_bytes() -> None:
    sim = sim_montecarlo.load_sim_kit(PROFILE).kit
    assert sim.model_sha256 == _sha(PROFILE / MODEL_FILE)
    assert sim.contract_sha256 == _sha(PROFILE / CONTRACT_FILE)
    assert sim.twin_sha256 == _sha(PROFILE / TWIN_FILE)
    assert fuel_plant.load_fuel_plant(PROFILE)[1] == _sha(PROFILE / "fuel_plant.yaml")
    assert fuel_plant.load_fuel_plant(PROFILE, SIM_PLANT)[1] == _sha(
        PROFILE / "fuel_plant_mv2.yaml"
    )
    assert load_manifold_plant(PROFILE)[1] == _sha(PROFILE / MANIFOLD_FILE)


def test_a_hash_covers_bytes_a_parse_would_throw_away(tmp_path: Path) -> None:
    """Comments, line endings and trailing blanks change the hash and not the
    model: the sha256 is of what is on disk, never of the parsed document."""
    for name in (MODEL_FILE, TWIN_FILE, CONTRACT_FILE):
        shutil.copy(PROFILE / name, tmp_path / name)
    expected = {}
    for name in (MODEL_FILE, TWIN_FILE, CONTRACT_FILE):
        raw = (tmp_path / name).read_bytes()
        edited = raw.replace(b"\n", b"\r\n") + b"\n# a trailing comment\n\n"
        (tmp_path / name).write_bytes(edited)
        expected[name] = hashlib.sha256(edited).hexdigest()
        assert expected[name] != _sha(PROFILE / name)
    assert load_application_model(tmp_path)[1] == expected[MODEL_FILE]
    assert load_twin_definition(tmp_path)[1] == expected[TWIN_FILE]
    assert load_contract(tmp_path)[1] == expected[CONTRACT_FILE]
    assert load_application_model(tmp_path)[0] == load_application_model(PROFILE)[0]
