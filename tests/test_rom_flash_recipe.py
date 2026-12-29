"""The ECU flash recipe schema + loader (W10 groundwork).

The recipe is the flash *process* (transports, RAM kernel, SecurityAccess
entry, page size, verify); the geometry stays in ``rom_map.yaml``. These tests
pin the shipped N50 recipe, the profile->platform resolution, and the
validators that keep an unrunnable or unsafe recipe from loading.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from src.analysis.rom_map import load_rom_map
from src.control.rom_flash_recipe import ROM_FLASH_FILE, FlashRecipe, load_flash_recipe
from src.vehicle.platforms import vehicle_data_file
from src.yaml_load import load_yaml
from tests.kline_builders import PROFILE as KLINE
from tests.rom_fixtures import PROFILE

PLATFORM_FLASH = PROFILE.parent / "platforms" / "nissan-xterra-n50" / ROM_FLASH_FILE


def _recipe_dict() -> dict[str, Any]:
    data = load_yaml(PLATFORM_FLASH.read_text())
    assert isinstance(data, dict)
    return data


def test_shipped_n50_recipe_loads_and_cross_checks_against_the_rom_map() -> None:
    recipe = load_flash_recipe(PLATFORM_FLASH, load_rom_map(PROFILE))
    assert recipe.schema_version == 1
    assert "kline" in recipe.transports and "can" in recipe.transports
    assert recipe.kernel.arch == "SH7058"
    assert recipe.kernel.supplied_out_of_band is True
    # Stock's, then the UpRev-patched program's: a converted ECM must still be
    # enterable, or the flash that put the program on it cannot take it off.
    assert recipe.entry.security_levels == [0x01, 0x03]
    assert recipe.entry.boot_delay_seconds > 0
    assert recipe.target.region == "active_calibration"
    assert recipe.target.page_size == 128
    assert recipe.entry.inter_request_ms < KLINE.timing.p3_min_ms
    assert recipe.verify.method == "kernel_crc16"


def test_the_2008_profile_resolves_to_the_shared_platform_recipe() -> None:
    # The profile ships no rom_flash.yaml of its own, so the N50 platform's is used.
    resolved = vehicle_data_file(PROFILE, ROM_FLASH_FILE, make="Nissan", model="Xterra", year=2008)
    assert resolved.path == PLATFORM_FLASH
    assert resolved.platform is not None


def test_a_recipe_without_kline_is_refused() -> None:
    bad = _recipe_dict()
    bad["transports"] = ["can"]
    with pytest.raises(ValidationError, match="must include 'kline'"):
        FlashRecipe.model_validate(bad)


def test_duplicate_transport_is_refused() -> None:
    bad = _recipe_dict()
    bad["transports"] = ["kline", "kline"]
    with pytest.raises(ValidationError, match="duplicate"):
        FlashRecipe.model_validate(bad)


def test_page_size_must_be_a_power_of_two() -> None:
    bad = _recipe_dict()
    bad["target"]["page_size"] = 100
    with pytest.raises(ValidationError, match="power of two"):
        FlashRecipe.model_validate(bad)


def test_a_recipe_cannot_ask_for_an_unverified_flash() -> None:
    # A flash this project performs is always verified against the exact bytes.
    bad = _recipe_dict()
    bad["verify"]["method"] = "none"
    with pytest.raises(ValidationError):
        FlashRecipe.model_validate(bad)


def test_kernel_must_be_declared_out_of_band() -> None:
    # The GPLv3 RAM kernel never ships in Git; the schema makes that unrepresentable.
    bad = _recipe_dict()
    bad["kernel"]["supplied_out_of_band"] = False
    with pytest.raises(ValidationError):
        FlashRecipe.model_validate(bad)


def test_empty_evidence_is_refused() -> None:
    bad = _recipe_dict()
    bad["kernel"]["evidence"] = ""
    with pytest.raises(ValidationError):
        FlashRecipe.model_validate(bad)


@pytest.mark.parametrize("levels", [[], [0x100], [0x00], [0x02], [0x01, 0x01]])
def test_security_levels_are_request_seed_sub_functions(levels: list[int]) -> None:
    bad = _recipe_dict()
    bad["entry"]["security_levels"] = levels
    with pytest.raises(ValidationError):
        FlashRecipe.model_validate(bad)


def test_loader_refuses_a_rom_map_with_no_erase_sectors() -> None:
    # Without erase sectors there is no region for the transport to resolve
    # active_calibration to, so the recipe cannot be run.
    rom_map = load_rom_map(PROFILE).model_copy(update={"erase_sectors": []})
    with pytest.raises(ValueError, match="no erase_sectors"):
        load_flash_recipe(PLATFORM_FLASH, rom_map)


def test_loader_without_a_rom_map_still_validates_the_recipe() -> None:
    recipe = load_flash_recipe(PLATFORM_FLASH, None)
    assert isinstance(recipe, FlashRecipe)


def test_recipe_dict_roundtrips_through_the_model() -> None:
    # The fixture mutation tests rely on model_dump producing a re-validatable dict.
    recipe = FlashRecipe.model_validate(_recipe_dict())
    again = FlashRecipe.model_validate(copy.deepcopy(recipe.model_dump()))
    assert again == recipe


# -- protect: sectors the flasher must never erase (W10.E) ---------------------


def test_the_shipped_recipe_protects_the_boot_block() -> None:
    """The code that answers SecurityAccess and accepts a kernel upload sits
    behind these, and this ECM has no boot-mode recovery wired up."""
    recipe = load_flash_recipe(PLATFORM_FLASH, load_rom_map(PROFILE))
    assert recipe.protect.erase_sectors == [0, 1, 2, 3, 4, 5, 6, 7]
    assert recipe.protect.evidence


def test_a_protected_sector_is_never_also_a_wear_sector() -> None:
    """A calibration flash erases wear.erase_sectors every time; if one were
    protected the recipe would contradict itself."""
    recipe = load_flash_recipe(PLATFORM_FLASH, load_rom_map(PROFILE))
    assert not set(recipe.protect.erase_sectors) & set(recipe.wear.erase_sectors)


def test_protect_is_required() -> None:
    bad = _recipe_dict()
    del bad["protect"]
    with pytest.raises(ValidationError, match="protect"):
        FlashRecipe.model_validate(bad)


def test_duplicate_protected_sector_is_refused() -> None:
    bad = _recipe_dict()
    bad["protect"]["erase_sectors"] = [0, 0]
    with pytest.raises(ValidationError, match="protect.erase_sectors has a duplicate"):
        FlashRecipe.model_validate(bad)


def test_a_negative_protected_sector_is_refused() -> None:
    bad = _recipe_dict()
    bad["protect"]["erase_sectors"] = [-1]
    with pytest.raises(ValidationError, match="never negative"):
        FlashRecipe.model_validate(bad)


def test_protecting_a_sector_the_rom_map_does_not_declare_is_refused(tmp_path: Path) -> None:
    """Naming an index nothing can erase protects nothing; the index is wrong."""
    bad = _recipe_dict()
    bad["protect"]["erase_sectors"] = [99]
    path = tmp_path / ROM_FLASH_FILE
    # JSON, not YAML: a YAML superset the repo loader reads, and no direct
    # yaml import in tests (tests/test_yaml_load.py).
    path.write_text(json.dumps(bad))
    with pytest.raises(ValueError, match="which the rom_map does not declare"):
        load_flash_recipe(path, load_rom_map(PROFILE))
