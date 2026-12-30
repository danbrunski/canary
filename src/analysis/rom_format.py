"""Which calibration layout a ROM image or a live ECM is in, and what writing
one onto the other would be (W10.E).

An N50 ECM reads its fuel targets from one of three places, and which one is a
property of the *program*, not of the calibration:

- **stock** -- the ECM reads the calibration's own copy, in the erase sector
  that holds the checksum words (the bench ECM, 1ZS02C).
- **patched** -- UpRev's firmware patch redirects that read to a RAM copy of
  the active map slot, so the ECM reads the block-15 slot (the dev truck,
  1ZS44A00000).
- **canary** -- CANary's own ROM (W12): the ECM reads a RAM copy of the
  calibration's own table, filled at every start. Flashed like a stock one.

One pointer word decides it (``rom_map.map_selector``), and the same word is
readable three ways that must agree: from a file's bytes, from a live ECM over
an ordinary ``23`` read, and from the running RAM kernel. This module is the
one classifier for all three, so "which layout is this?" is answered the same
way wherever it is asked.

**Why a classifier rather than a check at the point of flashing.** The write
path already refused a mismatch (:func:`src.control.ecu_flash._check_image_layout`),
but it could only do so *inside* a flash attempt, behind a kernel upload --
which made "what am I even looking at?" a question that cost an ECU session to
ask. The selector sits in flash like any other byte, so reading it needs no
kernel, no SecurityAccess and no write path at all: a layout is identified by
reading four bytes.

Nothing here writes, authorizes or permits anything. It names what an
operation *is*; whether it may proceed is :mod:`src.control.nonvolatile_write`'s
question, and the operator's.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from src.analysis.rom_map import MapSelectorSpec, RomMap

#: What a selector word says the layout is. ``unrecognised`` is a real answer
#: and the important one: a word that is no known value describes an ECU
#: state nothing here has classified, and an unclassified state never gets a
#: write.
RomFormat = Literal["stock", "patched", "canary", "unrecognised"]

#: What writing one image onto an ECU would be.
#:
#: ``calibration`` -- the image is the layout the ECM already reads, so only
#: the active calibration changes. The routine tuning flash.
#: ``conversion`` -- the image is *another* layout, so the flash changes
#: which program the ECM runs (loading an UpRev tune or CANary's ROM onto a
#: stock ECM, or reverting one to stock). Writes sectors a calibration flash never touches.
#: ``unclassified`` -- one of the two sides is not a layout this knows, so
#: what the write would do is unknown.
FlashIntent = Literal["calibration", "conversion", "unclassified"]


class FormatError(ValueError):
    """A layout could not be read: no selector declared, or a short image."""


@dataclass(frozen=True)
class FormatVerdict:
    """One selector word, read and classified."""

    format: RomFormat
    #: The word as read, big-endian.
    pointer: int
    #: Where it was read from, so a reader can check the same address itself.
    offset: int
    stock_pointer: int
    patched_pointer: int
    canary_pointer: int | None
    #: Where the word came from: ``image``, ``ecu`` or ``kernel``.
    source: str

    @property
    def known(self) -> bool:
        return self.format != "unrecognised"

    @property
    def known_values(self) -> str:
        """The values the map lists, for a refusal to name."""
        listed = f"stock 0x{self.stock_pointer:08X}, patched 0x{self.patched_pointer:08X}"
        if self.canary_pointer is None:
            return listed
        return f"{listed}, canary 0x{self.canary_pointer:08X}"

    @property
    def summary(self) -> str:
        return (
            f"{self.format} (selector @0x{self.offset:06X} = 0x{self.pointer:08X}, "
            f"read from the {self.source})"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "pointer": f"0x{self.pointer:08X}",
            "offset": f"0x{self.offset:06X}",
            "stock_pointer": f"0x{self.stock_pointer:08X}",
            "patched_pointer": f"0x{self.patched_pointer:08X}",
            "canary_pointer": (
                None if self.canary_pointer is None else f"0x{self.canary_pointer:08X}"
            ),
            "source": self.source,
            "known": self.known,
        }


@dataclass(frozen=True)
class IntentVerdict:
    """What flashing ``image`` onto ``ecu`` would be, and why."""

    intent: FlashIntent
    ecu: FormatVerdict
    image: FormatVerdict
    #: One sentence: what this operation changes, or why it is unclassified.
    detail: str

    @property
    def changes_program(self) -> bool:
        """The write would change which program the ECM runs.

        A caller that plans only the active calibration's sectors must refuse
        when this is true: those sectors are not where the difference is.
        """
        return self.intent == "conversion"

    def as_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "changes_program": self.changes_program,
            "detail": self.detail,
            "ecu": self.ecu.as_dict(),
            "image": self.image.as_dict(),
        }


def _selector(rom_map: RomMap) -> MapSelectorSpec:
    selector = rom_map.map_selector
    if selector is None:
        raise FormatError(
            "this rom_map declares no map_selector, so which calibration the ECM reads cannot "
            "be read at all. A map without one cannot classify a layout, and so cannot be "
            "flashed through."
        )
    return selector


def classify_pointer(pointer: int, selector: MapSelectorSpec, *, source: str) -> FormatVerdict:
    """Classify an already-read selector word.

    ``source`` names where the word came from, because the same address read
    from a file and from the ECU answer two different questions ("which layout
    was this image built for" and "which layout is the module in") and a
    verdict that did not say which was mistaken for the other.
    """
    return FormatVerdict(
        format=selector.layout(pointer) or "unrecognised",
        pointer=pointer,
        offset=selector.offset,
        stock_pointer=selector.stock_pointer,
        patched_pointer=selector.patched_pointer,
        canary_pointer=selector.canary_pointer,
        source=source,
    )


def image_format(image: bytes, rom_map: RomMap, *, source: str = "image") -> FormatVerdict:
    """The layout ``image`` was built for, read from its own selector word.

    The word is in the program area, in neither erase sector a calibration
    flash writes, so an image's copy of it is a statement about the program
    the image carries -- not about where its tables happen to sit.
    """
    selector = _selector(rom_map)
    end = selector.offset + 4
    if len(image) < end:
        raise FormatError(
            f"image is {len(image):,} bytes, which does not reach the selector at "
            f"0x{selector.offset:06X}; it is not an image of this vehicle's flash"
        )
    return classify_pointer(
        int.from_bytes(image[selector.offset : end], "big"), selector, source=source
    )


def selector_address(rom_map: RomMap) -> int:
    """Where to read the selector word from a live ECM (4 bytes, big-endian).

    So a caller reading it over the diagnostic path takes the address from the
    vehicle's map rather than from a literal somebody typed into a tool.
    """
    return _selector(rom_map).offset


def classify_intent(*, ecu: FormatVerdict, image: FormatVerdict) -> IntentVerdict:
    """What writing ``image`` onto an ECM reading ``ecu`` would be.

    The two verdicts must come from the same ``rom_map``: comparing selector
    words read at different addresses compares nothing. Checked, because the
    mistake is silent.
    """
    if ecu.offset != image.offset:
        raise FormatError(
            f"these verdicts were read at different addresses (0x{ecu.offset:06X} and "
            f"0x{image.offset:06X}), so they are not about the same selector"
        )
    if not ecu.known or not image.known:
        unknown = " and ".join(
            side for side, verdict in (("the ECU", ecu), ("the image", image)) if not verdict.known
        )
        return IntentVerdict(
            intent="unclassified",
            ecu=ecu,
            image=image,
            detail=(
                f"{unknown} reads a selector that is no layout this map knows "
                f"({ecu.known_values}), so what this write would change is unknown. An "
                "unclassified ECU state never gets a write."
            ),
        )
    if ecu.format == image.format:
        return IntentVerdict(
            intent="calibration",
            ecu=ecu,
            image=image,
            detail=(
                f"both the ECU and the image are {ecu.format}, so this writes the active "
                "calibration and leaves the program alone"
            ),
        )
    return IntentVerdict(
        intent="conversion",
        ecu=ecu,
        image=image,
        detail=(
            f"the ECU is {ecu.format} and the image is {image.format}, so this changes which "
            "program the ECM runs, not just its calibration. It writes erase sectors a "
            "calibration flash never touches, and the selector itself."
        ),
    )


__all__ = [
    "FlashIntent",
    "FormatError",
    "FormatVerdict",
    "IntentVerdict",
    "RomFormat",
    "classify_intent",
    "classify_pointer",
    "image_format",
    "selector_address",
]
