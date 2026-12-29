"""The ECU flash recipe: schema and loader (W10 groundwork).

The recipe is vehicle data (``rom_flash.yaml``, the profile's own or its
platform's: :func:`src.vehicle.platforms.vehicle_data_file`). It names *how*
this ECU is reprogrammed — the transports allowed, the RAM flash kernel the
flasher uploads, the K-line SecurityAccess entry, the program page size, and
how the write is verified — while the flash *geometry* (which sectors to erase, the
calibration/map-slot regions, the checksum words) stays in ``rom_map.yaml`` so
it is stated once. A future transport in :mod:`src.control` runs the recipe,
gated by :mod:`src.control.nonvolatile_write`; this module only validates it.

There is deliberately no flash transport here, and the recipe never carries the
RAM kernel's bytes or its sha256: that kernel (npkern, GPLv3) travels
out-of-band and is pinned in daemon config, never in Git.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator

from src.analysis.rom_map import RomMap
from src.strict_model import StrictModel
from src.yaml_load import load_yaml

#: File name of the recipe in a vehicle profile or platform directory.
ROM_FLASH_FILE = "rom_flash.yaml"

#: Transports the flasher may use for the running-kernel conversation. The
#: entry (SecurityAccess + kernel upload) is always K-line; ``can`` means the
#: kernel then speaks over ``can0`` (route 1, bench-proven 2026-12-28).
Transport = Literal["kline", "can"]

#: The calibration region the flasher programs. ``active_calibration`` means
#: "whichever region the ECM currently reads" -- the block-8 calibration copy
#: on a stock ROM, or the active block-15 map slot on a UpRev-patched one. The
#: transport resolves which at flash time from the rom_map and the live
#: map-selector pointer (0x55EC4), so one shared platform recipe serves both.
TargetRegion = Literal["active_calibration"]


class FlashKernel(StrictModel):
    """The RAM kernel the flasher uploads to erase/program flash.

    The stock ECU exposes no standard-UDS programming path for the calibration
    blocks, so the flasher uploads a small kernel over the K-line entry and
    runs it from RAM. Its binary is supplied out-of-band (scp / upload) and its
    sha256 is pinned in daemon config and verified at flash time -- never here.
    """

    arch: str = Field(min_length=1)
    #: The binary is never committed. This must be true; it documents the
    #: boundary so a reader does not look for a kernel path or hash in Git.
    supplied_out_of_band: Literal[True]
    evidence: str = Field(min_length=1)


class FlashEntry(StrictModel):
    """The K-line SecurityAccess entry that precedes the kernel upload."""

    #: requestSeed sub-functions, in the order to ask. Which one is served
    #: belongs to the program the ECM runs, not to the ECM: UpRev's patch moves
    #: it, so an ECM CANary converted answers a different one on the way back.
    security_levels: list[int] = Field(min_length=1)
    security_algorithm: str = Field(min_length=1)
    #: The ECM refuses SecurityAccess for a while after boot (7F 27 37); the
    #: flasher waits this long and retries before failing the seed.
    boot_delay_seconds: float = Field(ge=0, le=60)
    #: Gap between requests while the ECM's own program takes the kernel. Not
    #: the K-line profile's ``p3_min_ms``, which is what a diagnostic session
    #: needs; at 124 blocks this gap is most of the entry's time.
    inter_request_ms: float = Field(ge=0, le=100)
    evidence: str = Field(min_length=1)

    @field_validator("security_levels")
    @classmethod
    def _request_seed_levels(cls, levels: list[int]) -> list[int]:
        # An even sub-function is sendKey; asked for a seed it would spend one
        # of the ECM's two attempts on a key nobody computed.
        if any(not 0 < level < 0x7F or level % 2 == 0 for level in levels):
            raise ValueError("security_levels are requestSeed sub-functions: odd, 0x01 to 0x7D")
        if len(set(levels)) != len(levels):
            raise ValueError("security_levels lists a level twice")
        return levels


class FlashTarget(StrictModel):
    """Which region carries the calibration, and the program granularity.

    The addresses and erase sectors come from ``rom_map.yaml`` (stated once);
    this names only the region and the page size. The transport resolves the
    live calibration region at flash time (stock block-8 copy vs active
    block-15 map slot) from the rom_map and the 0x55EC4 map-selector pointer.
    """

    region: TargetRegion
    #: Bytes per program request. A power of two within one erase sector.
    page_size: int = Field(ge=1, le=0x1000)
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _page_size(self) -> FlashTarget:
        if self.page_size & (self.page_size - 1):
            raise ValueError(f"page_size {self.page_size} is not a power of two")
        return self


class FlashVerify(StrictModel):
    """How the write is confirmed: always, and always against flash itself."""

    #: Every sector written is compared with the image before the next one is
    #: erased, and again before the restart, by CRC16 over each 256 bytes,
    #: computed by the kernel from flash. The only method there is; a flash this
    #: project performs is always checked against the bytes it meant to write.
    method: Literal["kernel_crc16"]
    evidence: str = Field(min_length=1)


class FlashWear(StrictModel):
    """Which erase sectors a calibration flash spends a cycle on.

    Every flash erases these whatever bytes the edit touched -- on the N50 the
    2 KB map slots and the block holding the checksum words, which move every
    time. The flash is rated ~100 erase/write cycles per sector and a worn
    sector is terminal (boot-mode recovery writes the same silicon), so the
    ledger (:mod:`src.control.flash_wear`) seeds its pre-ledger count for
    exactly these from the recorded tune history.

    A required field, and platform data rather than code: the sectors differ
    per ECU, and on 2026-12-28 they were a number in a memory note and a
    paragraph in a skunkworks doc, which is the shape of constraint this
    project has learned nobody is stopped by.
    """

    erase_sectors: list[int] = Field(min_length=1)

    @model_validator(mode="after")
    def _distinct(self) -> FlashWear:
        if len(set(self.erase_sectors)) != len(self.erase_sectors):
            raise ValueError("wear.erase_sectors has a duplicate")
        if any(index < 0 for index in self.erase_sectors):
            raise ValueError("wear.erase_sectors indexes are erase-block indexes, never negative")
        return self


class FlashProtect(StrictModel):
    """Erase sectors this vehicle's flasher must never erase, and why.

    A calibration flash could not reach these anyway; a *conversion* -- a write
    that changes which program the ECM runs (:func:`src.control.ecu_flash.
    plan_image_equality`) -- plans from a diff and could, which is exactly when
    a declared refusal is worth having.

    On the N50 these are the boot sectors. The code that answers
    SecurityAccess and accepts a kernel upload lives behind them, so erasing
    one puts the only way back out of reach: a failed write there is not
    recoverable by anything CANary can do, and this ECM has no boot-mode
    recovery wired up. Every other sector is recoverable while the kernel is
    still running in RAM, because the kernel does not read flash to work.

    A required field: "never erase the boot block" was a sentence in a bench
    note, which is the shape of constraint this project has learned nobody is
    stopped by.
    """

    erase_sectors: list[int] = Field(min_length=1)
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _distinct(self) -> FlashProtect:
        if len(set(self.erase_sectors)) != len(self.erase_sectors):
            raise ValueError("protect.erase_sectors has a duplicate")
        if any(index < 0 for index in self.erase_sectors):
            raise ValueError(
                "protect.erase_sectors indexes are erase-block indexes, never negative"
            )
        return self


class FlashProvenance(StrictModel):
    capture: str = Field(min_length=1)
    evidence: str = Field(min_length=1)


class FlashRecipe(StrictModel):
    schema_version: Literal[1]
    transports: list[Transport] = Field(min_length=1)
    kernel: FlashKernel
    entry: FlashEntry
    target: FlashTarget
    verify: FlashVerify
    wear: FlashWear
    protect: FlashProtect
    provenance: FlashProvenance

    @model_validator(mode="after")
    def _transports(self) -> FlashRecipe:
        if "kline" not in self.transports:
            raise ValueError(
                "transports must include 'kline': the SecurityAccess entry and "
                "kernel upload are always over K-line"
            )
        if len(set(self.transports)) != len(self.transports):
            raise ValueError("transports has a duplicate")
        return self


def load_flash_recipe(path: Path, rom_map: RomMap | None) -> FlashRecipe:
    """The recipe at ``path``, refused when the rom_map describes nothing to flash.

    The recipe is process-level (transports, kernel, entry, page size) and the
    same for every N50 ECM; the geometry is the rom_map's. With a ``rom_map``
    the only cross-check is that it declares erase sectors -- without them there
    is no region for the transport to resolve ``active_calibration`` to.
    """
    recipe = FlashRecipe.model_validate(load_yaml(path.read_text()))
    if rom_map is None:
        return recipe
    if not rom_map.erase_sectors:
        raise ValueError(f"{ROM_FLASH_FILE}: the rom_map declares no erase_sectors to flash")
    declared = {sector.index for sector in rom_map.erase_sectors}
    unknown = sorted(set(recipe.protect.erase_sectors) - declared)
    if unknown:
        raise ValueError(
            f"{ROM_FLASH_FILE}: protect.erase_sectors names "
            f"{', '.join(map(str, unknown))}, which the rom_map does not declare. A sector "
            "nothing can erase is not protected by naming it here; the index is wrong."
        )
    return recipe


__all__ = [
    "ROM_FLASH_FILE",
    "FlashEntry",
    "FlashKernel",
    "FlashProtect",
    "FlashProvenance",
    "FlashRecipe",
    "FlashTarget",
    "FlashVerify",
    "Transport",
    "TargetRegion",
    "load_flash_recipe",
]
