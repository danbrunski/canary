"""A made-up factory ROM, the same ROM tuned, and the recipe that fits them (W12)."""

from __future__ import annotations

import hashlib
import random
import struct

from src.analysis.canary_program import BOOT, PROGRAM, CanaryProgram, load_canary_program
from src.analysis.rom_map import load_rom_map
from src.paths import DATA_DIR
from src.vehicle.platforms import CANARY_PROGRAM_FILE

RECIPE = load_canary_program(DATA_DIR / "platforms" / "nissan-xterra-n50" / CANARY_PROGRAM_FILE)
TUNED_MAP = load_rom_map(DATA_DIR / "nissan-xterra-2008")
CHECKSUMS = TUNED_MAP.checksums
CAL_ID = RECIPE.calibration.calibration_id
SPEED_CUT, SPEED_BYTE = 0x04F6F2, 0xFFFF111C


def factory_image() -> bytes:
    """A made-up factory ROM: noise, with one program word per table address."""
    image = bytearray(random.Random(12).randbytes(0x0E0000) + b"\xff" * 0x020000)  # noqa: S311
    for at, word in CHECKSUMS.markers.items():
        struct.pack_into(">I", image, at, word)
    for k, home in enumerate(home for t in RECIPE.tables for home in t.factory):
        struct.pack_into(">I", image, 0x030000 + 4 * k, home)
    image[PROGRAM.stop :] = RECIPE.above_program
    return CHECKSUMS.write(bytes(image)).rom


def tuned_image(factory: bytes, *, skip_pointer: bool = False) -> bytes:
    """The same ROM patched: pointers moved to RAM, the live tables in the slot."""
    image = bytearray(factory)
    for table in RECIPE.tables:
        live = bytes((table.slot_offset + 5 * i) & 0xFF for i in range(table.size))
        start = RECIPE.slot + table.slot_offset
        image[start : start + table.size] = live
    homes = {at: t.slot_offset for t in RECIPE.tables for at in t.factory}
    for at in range(PROGRAM.start, PROGRAM.stop, 4):
        (home,) = struct.unpack_from(">I", factory, at)
        if home in homes:
            struct.pack_into(">I", image, at, RECIPE.slot_ram + homes[home])
    # The patch's own code, in what the factory left as noise here.
    image[0x030800:0x030810] = b"PATCHPATCHPATCH!"
    for byte in RECIPE.calibration.required_bytes:
        image[byte.address] = byte.value
    for edit in RECIPE.calibration.edits:
        image[edit.address] = edit.was
    for at in CAL_ID.addresses:
        image[at : at + 11] = CAL_ID.was.encode()
    if skip_pointer:
        struct.pack_into(">I", image, 0x030400, RECIPE.slot_ram + 0x700)
    return CHECKSUMS.write(bytes(image)).rom


def factory_format_tune(factory: bytes, tuned: bytes) -> bytes:
    """``tuned``'s calibration on an ECM that was never patched: the factory's program, and
    nothing in the map slot."""
    image = bytearray(factory)
    image[BOOT.stop : PROGRAM.start] = tuned[BOOT.stop : PROGRAM.start]
    return CHECKSUMS.write(bytes(image)).rom


def with_leftovers(donor: bytes) -> list[bytes]:
    """``donor`` with something else in each place no hash covers: the calibration, Map 1, the
    slots after it, blank flash above them and the end words."""
    out = []
    for at in (0x9000, RECIPE.slot + 0x762, 0x0E1000, 0x0E4000, *RECIPE.end_words, 0x0FFFFF):
        image = bytearray(donor)
        image[at] ^= 0x5A
        out.append(CHECKSUMS.write(bytes(image)).rom)
    return out


def recipe_for(factory: bytes) -> CanaryProgram:
    program = RECIPE.factory_program.model_copy(
        update={
            "boot_sha256": hashlib.sha256(factory[: BOOT.stop]).hexdigest(),
            "program_sha256": hashlib.sha256(factory[PROGRAM.start : PROGRAM.stop]).hexdigest(),
        }
    )
    return RECIPE.model_copy(update={"factory_program": program})
