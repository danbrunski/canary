"""Any tune as the base of a simulation (W13.C).

The simulator models one program and reads each table where that program keeps it. Three
things about a base are settled here, before it runs:

* **CANary's own ROM** runs the same Nissan code on the same tables, kept at other
  addresses. :func:`modeled_base` checks that its program is that code, then gives the
  simulator a copy with the tables where the modeled program reads them, and the edits
  addressed to match. The copy exists in memory for one run. It is not a ROM: its
  checksums are stale, and no caller stores, exports or returns it.
* **Which engine a tune runs on** (:func:`on_its_engine`), which decides whether the
  fuel plant describes it. A flashed tune ran on the engine of its day. One with no flash
  on record can only be run on the engine in the vehicle now, and the result says that is
  what was taken.
* **The MAF curve the plant was fitted through** (:func:`with_plant_curve`, E09.8). A tune
  with another curve reports other airflow, and what it reports at a grid point takes both
  curves. The repo names the plant's by its hash and holds no ROM bytes, so the cells come
  from a ROM this machine has.
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from src.analysis.canary_program import (
    CanaryProgram,
    ProgramBuildError,
    factory_program,
    is_factory_format,
    map_of_image,
    programs_under,
)
from src.analysis.ecu_program import running_identity
from src.analysis.paired_scenarios import MAF_CURVE_TABLE, SimKit
from src.analysis.rom_edit_spec import BaseImage, BaseRef, EditSpec
from src.analysis.rom_map import RomMap
from src.analysis.sim_contract import SimulationRefusalError
from src.vehicle.tune_revisions import TuneRevisionRegistry

#: Why an image cannot be simulated: its program is not one the simulator models.
SIM_OTHER_PROGRAM = "sim_other_program"
#: What a result on CANary's own ROM states.
SIMULATED_LAYOUT = (
    "CANary's own ROM, simulated with its tables copied, in memory, to where the modeled "
    "program reads them. The two programs run the same Nissan code on the same tables, so "
    "the numbers are this ROM's; the addresses and image hashes under them are the copy's"
)


@dataclass(frozen=True)
class ModeledBase:
    """A base as the simulator reads it."""

    base: BaseImage
    kit: SimKit
    #: The image's own map, which its edits are written against.
    rom_map: RomMap
    slot: int
    #: What was done to the image to simulate it; None when it is simulated as it is.
    layout: str | None = None

    def spec(self, spec: EditSpec) -> EditSpec:
        """``spec`` as an edit of :attr:`base`: the same cells, where they are there."""
        if self.layout is None:
            return spec
        slotted = {t.id for t in self.kit.rom_map.tables if t.slot_offset is not None}
        ref = BaseRef(file=str(self.base.identity["file"]), sha256=self.base.image_sha256)
        edits = [
            e.model_copy(update={"slot": self.slot}) if e.table in slotted else e
            for e in spec.edits
        ]
        return spec.model_copy(update={"base": ref, "edits": edits})

    def simulated_as(self, candidate_sha256: str) -> dict[str, Any] | None:
        """The images that stood in for the caller's own, for the provenance."""
        if self.layout is None:
            return None
        return {
            "why": self.layout,
            "base_image_sha256": self.base.image_sha256,
            "candidate_image_sha256": candidate_sha256,
        }


def modeled_base(base: BaseImage, kit: SimKit, profile_dir: Path, *, slot: int) -> ModeledBase:
    """``base`` as the kit's simulator can read it. Refused (:data:`SIM_OTHER_PROGRAM`)
    when it is a ROM of CANary's own whose program is not the recorded one, and for a
    tune in the factory format: that has the calibration id the simulator models, and
    no table in the map slot the simulator reads."""
    if any(is_factory_format(base.image, p) for p in programs_under(Path(profile_dir).parent)):
        raise SimulationRefusalError(
            SIM_OTHER_PROGRAM,
            "this image has Nissan's own program, which reads its tables from the calibration, "
            "and the simulator reads them from a map slot. Make a CANary ROM from it: that can "
            "be simulated",
        )
    own = map_of_image(base.image, profile_dir)
    if own.calibration_ids == kit.rom_map.calibration_ids:
        return ModeledBase(base, kit, kit.rom_map, slot)
    program = next(
        p
        for p in programs_under(Path(profile_dir).parent)
        if p.calibration.calibration_id.value in own.calibration_ids
    )
    try:
        factory_program(base.image, program)
    except ProgramBuildError as exc:
        raise SimulationRefusalError(
            SIM_OTHER_PROGRAM,
            f"the image is calibration {', '.join(own.calibration_ids)}, CANary's own ROM, but "
            f"its program is not the one that ROM is built with ({exc.reason}: {exc.detail}), "
            "so nothing says the simulator models it",
        ) from exc
    image = _in_the_slot(base.image, program, kit.rom_map, slot)
    return ModeledBase(
        BaseImage(image, {**base.identity, "source": "file", "revision": None}),
        replace(kit, model=running_identity(image, kit.model)),
        own,
        slot,
        SIMULATED_LAYOUT,
    )


def _in_the_slot(image: bytes, program: CanaryProgram, rom_map: RomMap, slot: int) -> bytes:
    """``image`` with each table also in the map slot, from the address its own program
    (and its own map) reads it at, and the calibration id ``rom_map`` describes."""
    assert rom_map.map_slots is not None
    out, base = bytearray(image), rom_map.map_slots.slot_base(slot)
    for table in program.tables:
        home, at = table.factory[0], base + table.slot_offset
        out[at : at + table.size] = image[home : home + table.size]
    cal_id = program.calibration.calibration_id
    for at in cal_id.addresses:
        out[at : at + len(cal_id.was)] = cal_id.was.encode("ascii")
    return bytes(out)


def on_its_engine(
    modeled: ModeledBase,
    base: BaseImage,
    revision_match: Mapping[str, Any],
    registry: TuneRevisionRegistry | None,
) -> tuple[ModeledBase, str | None]:
    """``modeled`` with the engine the tune ran on, and what the result must say when
    that is taken rather than known. ``base`` is the caller's own image and
    ``revision_match`` what the ROM library found in the flash history for it."""
    kit, sha = modeled.kit, base.image_sha256
    flashes = [] if registry is None else registry.revisions
    flash = next((r for r in flashes if r.revision == base.identity["revision"]), None)
    why, said = revision_match.get("reason"), None
    if sha in kit.build_of_image:
        engine = kit.build_of_image[sha]
        if flash is None and why:
            said = f"{why}: run on the engine the vehicle's own flash record gives ({engine})"
    elif flash is not None:
        ran_on = kit.contract.hardware_at(flash.flashed_at)
        engine = None if ran_on is None else ran_on.id
    else:
        fitted = [h for h in kit.contract.hardware_configurations if h.in_service_until is None]
        engine = fitted[0].id if fitted else None
        said = (
            f"{why or 'no flash of this tune is on record'}: "
            "taken to run on the engine in the vehicle now "
            f"({engine or 'which engine_sim_contract.yaml does not name'})"
        )
    builds = {**kit.build_of_image, modeled.base.image_sha256: engine}
    return replace(modeled, kit=replace(kit, build_of_image=builds)), said


def with_plant_curve(kit: SimKit, base_image: bytes, images: Iterable[bytes]) -> SimKit:
    """``kit`` with the cells of the MAF curve its plant was fitted through, from the first
    of ``images`` that holds them. ``base_image`` is the base as the simulator reads it: when
    it has that curve itself, nothing is looked for and ``images`` is never read. Finding none
    is no refusal here: a run refuses when one of its points needs the curve."""
    wanted = kit.contract.plant_fit(kit.plant.plant_version).maf_curve_sha256
    table = kit.rom_map.table(MAF_CURVE_TABLE)
    at = kit.rom_map.table_address(table, None)

    def held(image: bytes) -> bytes | None:
        raw = image[at : at + table.size]
        return raw if hashlib.sha256(raw).hexdigest() == wanted else None

    if held(base_image) is not None:
        return kit
    found = next((raw for image in images if (raw := held(image)) is not None), None)
    if found is None:
        return kit
    return replace(kit, plant_maf_curve=struct.unpack(f">{len(found) // 2}H", found))


def library_images(root: Path) -> Iterator[bytes]:
    """Every plain image in a ROM library's directory, read as it is asked for. One that
    cannot be read is passed over: another may hold what is looked for."""
    for path in sorted(root.glob("*.bin")):
        try:
            yield path.read_bytes()
        except OSError:
            continue


__all__ = [
    "SIMULATED_LAYOUT",
    "SIM_OTHER_PROGRAM",
    "ModeledBase",
    "library_images",
    "modeled_base",
    "on_its_engine",
    "with_plant_curve",
]
