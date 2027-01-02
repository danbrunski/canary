"""The program's own checksum: the ECM adds part of it up while it runs, and sets P0605.

Receiver version 3 hooked a word inside that part and the build did not know of the two words
that cover it, so the first flash of it, on the bench ECM on 2027-01-01, set P0605."""

from __future__ import annotations

import struct

import pytest
from pydantic import ValidationError

from src.analysis.canary_program import (
    PROGRAM,
    CanaryProgram,
    ProgramBuildError,
    build_image,
    factory_program,
    load_canary_program,
    with_receiver,
)
from src.analysis.ecm_receiver import receiver_code
from src.analysis.ram_tables import load_ram_tables
from src.analysis.rom_image import checksum_verdict
from src.analysis.rom_map import load_rom_map
from src.analysis.rom_targets import ProgramChecksum
from src.paths import DATA_DIR
from tests.canary_program_builders import (
    CHECKSUMS,
    RECIPE,
    TUNED_MAP,
    factory_image,
    recipe_for,
    tuned_image,
)
from tests.receiver_builders import R, base_image

PLATFORM = DATA_DIR / "platforms" / "nissan-xterra-n50"
OWN = CHECKSUMS.program
HOOK = 0x021A78


@pytest.mark.parametrize("profile", ["nissan-xterra-2008", "5n1an08w28c539868"])
def test_both_ecms_maps_name_it_where_the_program_reads_it(profile: str) -> None:
    own = load_rom_map(DATA_DIR / profile).checksums.program
    assert own == ProgramChecksum(
        start=0x2040C, end=0x22628, sum_offset=0x20404, xor_offset=0x20408
    )


def test_a_changed_program_word_is_refused_though_the_outer_checksum_is_right() -> None:
    image = bytearray(tuned_image(factory_image()))
    assert checksum_verdict(bytes(image), CHECKSUMS)["ok"]
    image[HOOK] ^= 1
    # What the build of 2027-01-01 did: the calibration's two words and not the program's.
    outer_only = CHECKSUMS.model_copy(update={"program": None})
    hooked = outer_only.write(bytes(image)).rom
    assert checksum_verdict(hooked, outer_only)["ok"]
    verdict = checksum_verdict(hooked, CHECKSUMS)
    assert not verdict["ok"]
    assert "P0605" in verdict["reason"]
    with pytest.raises(ValueError, match="P0605"):
        CHECKSUMS.verify(hooked)
    assert checksum_verdict(CHECKSUMS.write(hooked).rom, CHECKSUMS)["ok"]


def replaceable_factory(spec: CanaryProgram) -> bytes:
    """A made-up factory ROM with what the receiver replaces, and blank flash where it goes."""
    image = bytearray(base_image())
    for k, home in enumerate(home for t in RECIPE.tables for home in t.factory):
        struct.pack_into(">I", image, 0x030000 + 4 * k, home)
    if spec.receiver.flow is not None:
        struct.pack_into(">I", image, HOOK, spec.receiver.flow.hook.was)
    image[R.config : PROGRAM.stop] = b"\xff" * (PROGRAM.stop - R.config)
    return CHECKSUMS.write(bytes(image)).rom


@pytest.mark.parametrize("name", ["canary_program.yaml", "canary_program_v3.yaml"])
def test_every_rom_of_canarys_own_is_right_by_both(name: str) -> None:
    spec = load_canary_program(PLATFORM / name)
    factory = replaceable_factory(spec)
    spec = spec.model_copy(update={"factory_program": recipe_for(factory).factory_program})
    limits = load_ram_tables(PLATFORM / "ram_tables.yaml", TUNED_MAP)
    tuned = bytearray(tuned_image(factory))
    for edit in spec.calibration.edits:
        tuned[edit.address] = edit.was
    tune = CHECKSUMS.write(bytes(tuned)).rom
    base = build_image(factory, tune, spec, CHECKSUMS).image
    code = receiver_code(spec.receiver)
    image = with_receiver(base, spec, CHECKSUMS, limits=limits, rom_map=TUNED_MAP, code=code)
    assert checksum_verdict(image, CHECKSUMS)["ok"]
    assert OWN is not None
    assert (OWN.stored(image) != OWN.stored(factory)) == (spec.receiver.flow is not None)
    # And it comes out again with the receiver.
    assert factory_program(image, spec)[0x020000:0x0E0000] == factory[0x020000:0x0E0000]


def test_a_map_without_it_builds_nothing() -> None:
    factory = factory_image()
    spec = recipe_for(factory)
    without = CHECKSUMS.model_copy(update={"program": None})
    with pytest.raises(ProgramBuildError) as caught:
        build_image(factory, tuned_image(factory), spec, without)
    assert caught.value.reason == "program_checksum"


@pytest.mark.parametrize(
    "change",
    [{"end": 0x2040C}, {"start": 0x2040D}, {"sum_offset": 0x20410}, {"xor_offset": 0x20404}],
)
def test_a_range_that_cannot_be_is_refused(change: dict[str, int]) -> None:
    assert OWN is not None
    with pytest.raises(ValidationError):
        ProgramChecksum.model_validate(OWN.model_dump() | change)


def test_an_image_too_short_for_it_is_refused() -> None:
    assert OWN is not None
    with pytest.raises(ValueError, match="past the end"):
        OWN.values(struct.pack(">I", 0) * 4)
