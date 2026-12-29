"""Layout detection: which calibration copy a ROM image or a live ECM reads,
and what writing one onto the other would be (W10.E).

The facts under test are the shipped 2008 map's: the selector word at
0x055EC4, 0x0000A169 on a stock ROM (the ECM reads the block-8 calibration
copy) and 0xFFFFB260 on an UpRev-patched one (it reads the active block-15 map
slot).
"""

from __future__ import annotations

import pytest

from src.analysis.rom_format import (
    FormatError,
    classify_intent,
    classify_pointer,
    image_format,
    selector_address,
)
from src.analysis.rom_map import MapSelectorSpec, RomMap
from tests.rom_fixtures import IMAGE_SIZE, xterra_map


def selector() -> MapSelectorSpec:
    spec = xterra_map().map_selector
    assert spec is not None, "the shipped 2008 map declares a selector"
    return spec


def image_with(pointer: int, *, size: int = IMAGE_SIZE) -> bytes:
    """A ``size``-byte image whose selector word is ``pointer``.

    Truncated to ``size`` last: writing the word into a shorter buffer would
    extend it, and the short-image test needs an image that really is short.
    """
    spec = selector()
    image = bytearray(b"\x5a" * max(size, spec.offset + 4))
    image[spec.offset : spec.offset + 4] = pointer.to_bytes(4, "big")
    return bytes(image[:size])


def mapless() -> RomMap:
    """The shipped map with its selector removed."""
    return xterra_map().model_copy(update={"map_selector": None})


# -- classifying one word ---------------------------------------------------


def test_the_stock_pointer_reads_stock() -> None:
    spec = selector()
    verdict = classify_pointer(spec.stock_pointer, spec, source="ecu")
    assert verdict.format == "stock"
    assert verdict.known
    assert verdict.source == "ecu"
    assert verdict.offset == spec.offset


def test_the_patched_pointer_reads_patched() -> None:
    spec = selector()
    assert classify_pointer(spec.patched_pointer, spec, source="image").format == "patched"


def test_any_other_word_is_unrecognised_rather_than_guessed() -> None:
    """The answer that matters: an ECU state nothing has classified.

    Returning "stock" for an unknown word would hand a write path a layout
    nobody checked, which is the one outcome every guard here exists to stop.
    """
    verdict = classify_pointer(0xDEADBEEF, selector(), source="ecu")
    assert verdict.format == "unrecognised"
    assert not verdict.known


def test_the_verdict_names_where_the_word_came_from() -> None:
    """ "Which layout was this image built for" and "which layout is the module
    in" are different questions read from the same address."""
    spec = selector()
    assert "read from the ecu" in classify_pointer(spec.stock_pointer, spec, source="ecu").summary
    assert (
        "read from the kernel"
        in classify_pointer(spec.stock_pointer, spec, source="kernel").summary
    )


def test_the_verdict_reports_the_address_it_read() -> None:
    """So a reader can check the same four bytes themselves."""
    spec = selector()
    payload = classify_pointer(spec.stock_pointer, spec, source="image").as_dict()
    assert payload["offset"] == f"0x{spec.offset:06X}"
    assert payload["pointer"] == f"0x{spec.stock_pointer:08X}"
    assert payload["stock_pointer"] == f"0x{spec.stock_pointer:08X}"
    assert payload["patched_pointer"] == f"0x{spec.patched_pointer:08X}"


# -- reading a word out of an image -----------------------------------------


def test_an_image_is_classified_from_its_own_selector() -> None:
    spec = selector()
    assert image_format(image_with(spec.stock_pointer), xterra_map()).format == "stock"
    assert image_format(image_with(spec.patched_pointer), xterra_map()).format == "patched"


def test_an_image_defaults_to_saying_it_came_from_a_file() -> None:
    assert image_format(image_with(selector().stock_pointer), xterra_map()).source == "image"


def test_a_map_with_no_selector_cannot_classify_anything() -> None:
    with pytest.raises(FormatError, match="declares no map_selector"):
        image_format(image_with(selector().stock_pointer), mapless())


def test_selector_address_refuses_a_map_with_no_selector() -> None:
    with pytest.raises(FormatError, match="declares no map_selector"):
        selector_address(mapless())


def test_selector_address_comes_from_the_map_not_a_literal() -> None:
    assert selector_address(xterra_map()) == selector().offset


def test_an_image_too_short_to_hold_the_selector_is_refused() -> None:
    """Not classified as unrecognised: nothing was read."""
    spec = selector()
    with pytest.raises(FormatError, match="does not reach the selector"):
        image_format(image_with(spec.stock_pointer, size=spec.offset + 2), xterra_map())


# -- classifying the operation ----------------------------------------------


def test_same_layout_both_sides_is_a_calibration_flash() -> None:
    spec = selector()
    both = classify_pointer(spec.patched_pointer, spec, source="ecu")
    verdict = classify_intent(ecu=both, image=both)
    assert verdict.intent == "calibration"
    assert not verdict.changes_program
    assert "leaves the program alone" in verdict.detail


def test_stock_ecu_and_patched_image_is_a_conversion() -> None:
    """Loading an UpRev tune onto the stock bench ECM."""
    spec = selector()
    verdict = classify_intent(
        ecu=classify_pointer(spec.stock_pointer, spec, source="ecu"),
        image=classify_pointer(spec.patched_pointer, spec, source="image"),
    )
    assert verdict.intent == "conversion"
    assert verdict.changes_program
    assert "changes which program the ECM runs" in verdict.detail


def test_patched_ecu_and_stock_image_is_also_a_conversion() -> None:
    """Reverting the bench ECM to stock is the same operation, back."""
    spec = selector()
    verdict = classify_intent(
        ecu=classify_pointer(spec.patched_pointer, spec, source="ecu"),
        image=classify_pointer(spec.stock_pointer, spec, source="image"),
    )
    assert verdict.intent == "conversion"
    assert verdict.changes_program


@pytest.mark.parametrize("side", ["ecu", "image"])
def test_an_unrecognised_word_on_either_side_is_unclassified(side: str) -> None:
    spec = selector()
    known = classify_pointer(spec.stock_pointer, spec, source="ecu")
    unknown = classify_pointer(0x00C0FFEE, spec, source=side)
    pair = {"ecu": known, "image": known} | {side: unknown}
    verdict = classify_intent(ecu=pair["ecu"], image=pair["image"])
    assert verdict.intent == "unclassified"
    assert not verdict.changes_program
    assert "never gets a write" in verdict.detail


def test_an_unclassified_verdict_names_which_side_was_unknown() -> None:
    spec = selector()
    verdict = classify_intent(
        ecu=classify_pointer(0x00C0FFEE, spec, source="ecu"),
        image=classify_pointer(spec.stock_pointer, spec, source="image"),
    )
    assert "the ECU reads a selector" in verdict.detail
    verdict = classify_intent(
        ecu=classify_pointer(spec.stock_pointer, spec, source="ecu"),
        image=classify_pointer(0x00C0FFEE, spec, source="image"),
    )
    assert "the image reads a selector" in verdict.detail


def test_verdicts_read_at_different_addresses_are_refused() -> None:
    """Two selector words from two maps compare nothing. The mistake is silent,
    so it is checked rather than documented."""
    spec = selector()
    other = spec.model_copy(update={"offset": spec.offset + 4})
    with pytest.raises(FormatError, match="different addresses"):
        classify_intent(
            ecu=classify_pointer(spec.stock_pointer, spec, source="ecu"),
            image=classify_pointer(spec.stock_pointer, other, source="image"),
        )


def test_the_payload_carries_both_sides_and_the_verdict() -> None:
    spec = selector()
    payload = classify_intent(
        ecu=classify_pointer(spec.stock_pointer, spec, source="ecu"),
        image=classify_pointer(spec.patched_pointer, spec, source="image"),
    ).as_dict()
    assert payload["intent"] == "conversion"
    assert payload["changes_program"] is True
    assert payload["ecu"]["format"] == "stock"
    assert payload["image"]["format"] == "patched"
