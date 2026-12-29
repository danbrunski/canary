"""Planning a conversion: make this ECU's flash equal this image (W10.E).

A conversion is the write a calibration flash cannot express -- it changes
which *program* the ECM runs. Loading an UpRev tune onto the stock bench ECM,
reverting that ECM to its own stock image, putting a format of our own on the
truck and reverting it to UpRev are all one operation and differ only in which
image is which.

The plan comes from a diff against a full read of the module's own flash, so
nothing is planned from an assumption about what it holds, and the read that
plans the write is also the way back.
"""

from __future__ import annotations

import pytest

from src.analysis.rom_map import RomMap
from src.control.ecu_flash import (
    FlashDifference,
    KernelFlashError,
    flash_difference,
    plan_image_equality,
)
from tests.ecu_flash_builders import populated_image
from tests.rom_fixtures import xterra_map

#: The N50's boot block: what the shipped recipe protects.
BOOT = (0, 1, 2, 3, 4, 5, 6, 7)


def rom_map() -> RomMap:
    return xterra_map()


def sector_span(index: int) -> tuple[int, int]:
    (sector,) = [s for s in rom_map().erase_sectors if s.index == index]
    return sector.start, sector.end


def changed_in(image: bytearray, index: int, *, byte: int = 0x5A) -> bytearray:
    """``image`` with one byte of erase sector ``index`` altered."""
    start, _ = sector_span(index)
    out = bytearray(image)
    out[start] = byte if out[start] != byte else byte ^ 0xFF
    return out


def difference(
    current: bytes | bytearray, image: bytes | bytearray, *, of: RomMap | None = None
) -> FlashDifference:
    """``image`` against a module holding ``current``."""
    return flash_difference(
        rom_map=of or rom_map(),
        image=bytes(image),
        holds=lambda start, data: bytes(current[start : start + len(data)]) == data,
    )


def plan(
    current: bytes | bytearray,
    image: bytes | bytearray,
    *,
    protected: tuple[int, ...] = BOOT,
) -> list[int]:
    """The erase-sector indexes the plan would program, in order."""
    return [
        block.index
        for block in plan_image_equality(
            rom_map=rom_map(),
            image=bytes(image),
            difference=difference(current, image),
            protected=protected,
        )
    ]


# -- what gets written ------------------------------------------------------


def test_only_the_sectors_that_differ_are_programmed() -> None:
    """The point of the diff: ten of sixteen sectors are identical between the
    bench ECM and the truck, and an identical sector costs no wear and cannot
    be damaged if it is never erased."""
    current = populated_image()
    assert plan(current, changed_in(current, 10)) == [10]


def test_several_differing_sectors_are_all_programmed() -> None:
    current = populated_image()
    target = changed_in(changed_in(changed_in(current, 9), 11), 14)
    assert plan(current, target) == [9, 11, 14]


def test_the_sector_holding_the_checksum_words_is_written_last() -> None:
    """A conversion interrupted part-way then leaves an image whose checksum
    does not match its contents, rather than one that claims to be valid and
    is not."""
    current = populated_image()
    checksum_sector = 8
    assert sector_span(checksum_sector)[0] <= rom_map().checksums.sum_offset
    target = changed_in(changed_in(changed_in(current, checksum_sector), 15), 10)
    assert plan(current, target) == [10, 15, checksum_sector]


def test_the_other_sectors_go_in_ascending_address_order() -> None:
    current = populated_image()
    target = changed_in(changed_in(changed_in(current, 14), 9), 11)
    assert plan(current, target) == [9, 11, 14]


def test_the_planned_bytes_are_the_images_own() -> None:
    current = populated_image()
    target = changed_in(current, 12)
    (block,) = plan_image_equality(
        rom_map=rom_map(),
        image=bytes(target),
        difference=difference(current, target),
        protected=BOOT,
    )
    start, end = sector_span(12)
    assert block.start == start
    assert block.data == bytes(target[start : end + 1])
    assert block.length == end + 1 - start


def test_a_stock_to_patched_conversion_writes_the_selectors_own_sector() -> None:
    """The selector is in the program area, which is why a calibration flash
    cannot convert anything: the word that decides the layout is not in either
    sector such a flash writes."""
    current = populated_image(patched=False)
    target = populated_image(patched=True)
    written = plan(current, target)
    selector = rom_map().map_selector
    assert selector is not None
    (holding,) = [s.index for s in rom_map().erase_sectors if s.start <= selector.offset <= s.end]
    assert holding in written, f"sector {holding} holds the selector and must be written"


def test_the_reverse_conversion_plans_the_same_sectors() -> None:
    """Reverting is the same operation, back: the bench ECM returns to stock by
    the same path it left it."""
    stock = populated_image(patched=False)
    patched = populated_image(patched=True)
    assert plan(stock, patched) == plan(patched, stock)


# -- the refusals, all before any erase -------------------------------------


@pytest.mark.parametrize("protected_sector", BOOT)
def test_a_differing_protected_sector_is_refused(protected_sector: int) -> None:
    """The one refusal that cannot be argued with: those sectors hold the code
    that accepts a kernel upload, so a failed write there is not recoverable
    by anything this tool can do."""
    current = populated_image()
    with pytest.raises(KernelFlashError, match="protected erase sector"):
        plan(current, changed_in(current, protected_sector))


def test_the_refusal_names_every_protected_sector_that_differs() -> None:
    current = populated_image()
    target = changed_in(changed_in(current, 2), 5)
    with pytest.raises(KernelFlashError, match="protected erase sectors 2, 5"):
        plan(current, target)


def test_a_protected_sector_that_matches_is_not_in_the_way() -> None:
    """Protection refuses a *difference*, not the sector's existence: the
    normal conversion leaves boot alone and proceeds."""
    current = populated_image()
    assert plan(current, changed_in(current, 11)) == [11]


def test_nothing_to_write_is_refused_rather_than_run() -> None:
    """No ECU session is spent to discover the module already holds this image."""
    current = populated_image()
    with pytest.raises(KernelFlashError, match="already equals this image"):
        plan(current, current)


def test_an_image_of_the_wrong_size_is_refused() -> None:
    current = populated_image()
    with pytest.raises(KernelFlashError, match="image is 16 bytes"):
        plan(current, bytes(16))


def test_a_difference_outside_every_erase_sector_is_refused() -> None:
    """The flash would report success and leave the module *not* equal to the
    image -- the one thing the plan promises. Checked against a map whose
    sectors do not tile its image."""
    full = rom_map()
    holed = full.model_copy(
        update={"erase_sectors": [s for s in full.erase_sectors if s.index != 12]}
    )
    current = populated_image()
    start, _ = sector_span(12)
    target = bytearray(current)
    target[start] ^= 0xFF
    with pytest.raises(KernelFlashError, match="outside every erase sector"):
        plan_image_equality(
            rom_map=holed,
            image=bytes(target),
            difference=difference(current, target, of=holed),
            protected=BOOT,
        )


def test_a_gap_in_the_geometry_is_fine_while_nothing_there_differs() -> None:
    """The refusal is about an unreachable *difference*, not about the gap."""
    full = rom_map()
    holed = full.model_copy(
        update={"erase_sectors": [s for s in full.erase_sectors if s.index != 12]}
    )
    current = populated_image()
    target = changed_in(current, 10)
    blocks = plan_image_equality(
        rom_map=holed,
        image=bytes(target),
        difference=difference(current, target, of=holed),
        protected=BOOT,
    )
    assert [b.index for b in blocks] == [10]


def test_the_shipped_map_covers_its_whole_image() -> None:
    """So the gap refusal above never fires on this vehicle."""
    full = rom_map()
    covered = sum(s.end + 1 - s.start for s in full.erase_sectors)
    assert covered == full.image_size


def test_an_empty_protected_set_is_allowed_but_nothing_ships_one() -> None:
    """The guard is the recipe's to declare; the planner does not invent one.
    The N50 recipe declares the boot block, and a test in the recipe suite
    pins that -- here only that the planner honours what it is handed."""
    current = populated_image()
    assert plan(current, changed_in(current, 3), protected=()) == [3]
