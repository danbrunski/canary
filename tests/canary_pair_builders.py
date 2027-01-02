"""One tune in both forms: an UpRev-format image and CANary's own ROM built from it.

Moved out of ``tests/test_rom_sim_base.py``, bodies unchanged, for the tests that hold an
analysis to the same numbers from either (W13.C, W12.E4). The made-up pair holds no ROM
bytes; the real one skips without the operator's files.
"""

from __future__ import annotations

import dataclasses
import re
import shutil
import struct
from pathlib import Path
from typing import Any

import pytest

from src.analysis import rom_editor
from src.analysis.canary_program import (
    BOOT,
    PROGRAM,
    CanaryProgram,
    build_image,
    load_canary_program,
    programs_under,
    with_receiver,
)
from src.analysis.ecm_receiver import EMPTY_ENTRY, load_receiver_code
from src.analysis.ecu_application import program_sha256
from src.analysis.paired_scenarios import SimKit, load_kit
from src.analysis.ram_tables import load_ram_tables
from src.analysis.rom_image import read_calibration_id, sha256_hex
from src.analysis.rom_map import RomMap
from src.paths import DATA_DIR, REPO_ROOT
from src.vehicle.platforms import CANARY_PROGRAM_FILE
from src.vehicle.tune_revisions import TuneRevisionRegistry
from tests.rom_fixtures import PROFILE, bench_conversion_tune, bench_ecu_image, load_byte_image
from tests.sim_builders import build_kit_and_image, request

PLATFORM = DATA_DIR / "platforms" / "nissan-xterra-n50"
RECIPE = load_canary_program(PLATFORM / CANARY_PROGRAM_FILE)
CODE = load_receiver_code(REPO_ROOT / "firmware" / "ecm-ram-tables")
UNFLASHED = {"status": "unrecognised", "revision": None, "reference": None}
#: ``(address, size)`` of what ``load_byte_image`` places.
LOAD_BYTE_INPUTS = (
    (0xEE6A, 64),
    (0xDD94, 64),
    (0xEAEC, 32),
    (0xEACC, 32),
    (0x8D25, 1),
    (0x8ED2, 2),
    (0x90BE, 2),
    (0x82FE, 1),
)
#: Rows the Fuel Comp edit reaches, and one above where enrichment starts.
RPM_EDGES = [1800.0, 2600.0, 4000.0, 4800.0]


@dataclasses.dataclass(frozen=True)
class Pair:
    """A tune in the UpRev format and the CANary ROM built from it."""

    kit: SimKit
    profile: Path
    tuned: bytes
    canary: bytes

    @property
    def rom_map(self) -> RomMap:
        return self.kit.rom_map

    def simulate(
        self,
        image: bytes,
        edits: list[dict[str, Any]],
        match: dict[str, Any] | None = None,
        registry: TuneRevisionRegistry | None = None,
        **over: Any,
    ) -> dict[str, Any]:
        """The same edits on either image: in CANary's ROM a table has one address."""
        if image is not self.tuned and read_calibration_id(image, self.rom_map) != (
            RECIPE.calibration.calibration_id.was
        ):
            edits = [{k: v for k, v in e.items() if k != "slot"} for e in edits]
        over = {"edits": edits, "draws": 4, "rpm_edges": RPM_EDGES, **over}
        body = rom_editor.SimRequest.model_validate(request(**over))
        return rom_editor.simulate_edits(
            image, match or UNFLASHED, body, self.profile, kit=self.kit, registry=registry
        )


def built(factory: bytes, tuned: bytes, recipe: CanaryProgram, rom_map: RomMap) -> bytes:
    limits = load_ram_tables(PLATFORM / "ram_tables.yaml", rom_map)
    base = build_image(factory, tuned, recipe, rom_map.checksums).image
    return with_receiver(base, recipe, rom_map.checksums, limits=limits, rom_map=rom_map, code=CODE)


def made_up_pair(data: Path) -> Pair:
    """A made-up program in both forms, and a vehicle (under ``data``) whose recipe
    names its hashes."""
    kit, noise = build_kit_and_image()
    checksums, receiver = kit.rom_map.checksums, RECIPE.receiver
    homes = {t.id: t for t in RECIPE.tables}
    factory, tuned = bytearray(noise), bytearray(noise)
    for table in receiver.tables:
        for k, at in enumerate(table.pointers):
            moved = homes.get(table.id)
            if moved is None:  # the other tuner's program reads it from flash too
                struct.pack_into(">I", factory, at, RECIPE.homes[table.id][0])
                struct.pack_into(">I", tuned, at, RECIPE.homes[table.id][0])
                continue
            struct.pack_into(">I", factory, at, moved.factory[k % len(moved.factory)])
            struct.pack_into(">I", tuned, at, RECIPE.slot_ram + moved.slot_offset)
    for image in (factory, tuned):
        struct.pack_into(">I", image, receiver.start_up_hook.address, receiver.start_up_hook.was)
        image[receiver.service.map_byte] = 0xFF
        image[receiver.service.entry : receiver.service.entry + 24] = EMPTY_ENTRY
        image[receiver.config : PROGRAM.stop] = b"\xff" * (PROGRAM.stop - receiver.config)
    for byte in RECIPE.calibration.required_bytes:
        tuned[byte.address] = byte.value
    for edit in RECIPE.calibration.edits:
        tuned[edit.address] = edit.was
    for trim in RECIPE.tables:  # a plausible trim: 127 has no room for an edit
        if trim.id.startswith("timing_trim"):
            at = RECIPE.slot + trim.slot_offset
            tuned[at : at + trim.size] = bytes(55 + k % 8 for k in range(trim.size))
    curves = load_byte_image()  # Fuel Comp's load byte: curves that rise
    for at, size in LOAD_BYTE_INPUTS:
        tuned[at : at + size] = curves[at : at + size]
    cal_id = RECIPE.calibration.calibration_id
    for at in cal_id.addresses:
        tuned[at : at + len(cal_id.was)] = cal_id.was.encode()
    factory[PROGRAM.stop :] = RECIPE.above_program
    factory = bytearray(checksums.write(bytes(factory)).rom)

    profile = data / PROFILE.name
    shutil.copytree(PROFILE, profile, ignore=shutil.ignore_patterns("_candidates", "_prior"))
    platform = data / "platforms" / PLATFORM.name
    platform.mkdir(parents=True)
    text = (PLATFORM / CANARY_PROGRAM_FILE).read_text()
    for name, span in (("boot", BOOT), ("program", PROGRAM)):
        sha = sha256_hex(bytes(factory[span.start : span.stop]))
        text = re.sub(rf"{name}_sha256: \w+", f"{name}_sha256: {sha}", text)
    (platform / CANARY_PROGRAM_FILE).write_text(text)
    recipe = load_canary_program(platform / CANARY_PROGRAM_FILE)

    whole = checksums.write(bytes(tuned)).rom
    program = kit.model.program
    identity = program.identity.model_copy(update={"sha256": program_sha256(whole, kit.model)})
    model = kit.model.model_copy(
        update={"program": program.model_copy(update={"identity": identity})}
    )
    return Pair(
        dataclasses.replace(kit, model=model, programs=tuple(programs_under(data))),
        profile,
        whole,
        built(bytes(factory), whole, recipe, kit.rom_map),
    )


def real_pair() -> Pair:
    """The operator's own tune and the ROM built from it, or a skip."""
    bench, truck = bench_ecu_image(), bench_conversion_tune()
    if bench is None or truck is None:
        pytest.skip("the operator's ROM images are not on this machine")
    kit = load_kit(PROFILE)
    return Pair(kit, PROFILE, truck, built(bench, truck, RECIPE, kit.rom_map))
