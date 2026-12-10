"""The target-equivalence-ratio twin's definition: ``target_phi_twin.yaml``, as a schema (E02).

Everything vehicle-specific about the twin (channels, units, gates, regions, where the
table lives) is the profile's file; this is its shape. It was the first 270 lines of
:mod:`src.analysis.target_phi`, which re-exports the four names its importers use
(:class:`TwinDefinition`, :class:`MapIdentity`, :func:`load_twin_definition`,
:data:`TWIN_FILE`); a learned constraint is a field here, not a comment there.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from src.strict_model import StrictModel
from src.yaml_load import load_yaml_model

TWIN_FILE = "target_phi_twin.yaml"


_SPEC = r"^[a-z]+:[A-Za-z0-9_]+$"


class VerifiedImage(StrictModel):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    revision: str = Field(min_length=1)


class Program(StrictModel):
    calibration_id: str = Field(min_length=1)
    verified_images: list[VerifiedImage] = Field(min_length=1)
    evidence: str = Field(min_length=1)


class TableAxisRef(StrictModel):
    rom_map_axis: str = Field(min_length=1)
    input: Literal["rpm", "load"]
    compare_multiplier: int = Field(ge=1)


class TableRef(StrictModel):
    rom_map_kind: str = Field(min_length=1)
    rows: TableAxisRef
    columns: TableAxisRef
    cell_to_word_shift: int = Field(ge=0, le=16)
    evidence: str = Field(min_length=1)


class RawInput(StrictModel):
    """A lookup input. ``raw_counts`` is the only unit the kernel accepts: a
    channel stored scaled is returned to whole counts through its own catalog
    decode, never fed at its display scale."""

    channel: str = Field(pattern=_SPEC)
    units: Literal["raw_counts"]
    bits: Literal[8, 16, 32]
    evidence: str = Field(min_length=1)


class FlagInput(RawInput):
    bit: int = Field(ge=0, le=31)
    forces: Literal["last_column"]


class Inputs(StrictModel):
    load: RawInput
    rpm: RawInput
    forced_column_flag: FlagInput

    def channels(self) -> dict[str, str]:
        return {
            "load": self.load.channel,
            "rpm": self.rpm.channel,
            "flag": self.forced_column_flag.channel,
        }


class MagicRule(StrictModel):
    channel: str = Field(pattern=_SPEC)
    valid: int


class ActiveMapRule(StrictModel):
    channel: str = Field(pattern=_SPEC)
    committed_min: int = Field(ge=0)
    committed_max: int = Field(ge=0)


class SelectorRule(StrictModel):
    channel: str = Field(pattern=_SPEC)


class DefaultSlot(StrictModel):
    active_map: int
    selector: int
    slot: int = Field(ge=1)
    evidence: str = Field(min_length=1)


class MapIdentity(StrictModel):
    magic: MagicRule
    active_map: ActiveMapRule
    selector: SelectorRule
    default_slot: DefaultSlot
    max_age_s: float = Field(gt=0)

    def channels(self) -> list[str]:
        return [self.magic.channel, self.active_map.channel, self.selector.channel]


class Reference(StrictModel):
    channel: str = Field(pattern=_SPEC)
    sentinel_channel: str = Field(pattern=_SPEC)
    q_bits: int = Field(ge=1, le=16)


class EnrichmentGate(StrictModel):
    floor_cell: int
    threshold_cell: int
    hysteresis_cells: int = Field(ge=0)
    rom_threshold_offset: int = Field(ge=0)
    rom_release_offset: int = Field(ge=0)


class ScaleCurve(StrictModel):
    rom_offset: int = Field(ge=0)
    entries: int = Field(ge=1)
    identity_value: int


class FinalCommand(StrictModel):
    """The decoded constants between the lookup and ``0xFFFF174B`` that the
    twin implements. Whether the path on to the final word is resolved is the
    application model's to say (``ecu_application_model.yaml``), not this
    file's: a status here is refused."""

    enrichment_gate: EnrichmentGate
    enrichment_scale_curve: ScaleCurve
    evidence: str = Field(min_length=1)


class CoolantGate(StrictModel):
    sources: list[str] = Field(min_length=1)
    min_c: float
    max_age_s: float = Field(gt=0)
    status: Literal["proposed", "qualified"]


class ModeGate(StrictModel):
    channel: str = Field(pattern=_SPEC)
    states: dict[int, str] = Field(min_length=1)
    eligible: list[str] = Field(min_length=1)
    max_age_s: float = Field(gt=0)
    status: Literal["proposed", "qualified"]

    @model_validator(mode="after")
    def _eligible_named(self) -> ModeGate:
        unknown = set(self.eligible) - set(self.states.values())
        if unknown:
            raise ValueError(f"mode gate: eligible names no declared state: {sorted(unknown)}")
        return self


class SteadyChannel(StrictModel):
    channel: str = Field(pattern=_SPEC)
    max_span: float | None = Field(default=None, gt=0)
    max_relative_span: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _one_limit(self) -> SteadyChannel:
        if (self.max_span is None) == (self.max_relative_span is None):
            raise ValueError(f"{self.channel}: give exactly one of max_span, max_relative_span")
        return self


class SteadinessGate(StrictModel):
    dwell_s: float = Field(gt=0)
    min_samples: int = Field(ge=2)
    channels: list[SteadyChannel] = Field(min_length=1)
    status: Literal["proposed", "qualified"]


class Gates(StrictModel):
    max_acquisition_skew_s: float = Field(gt=0)
    clock: Literal["acquired"]
    coolant: CoolantGate
    mode: ModeGate
    steadiness: SteadinessGate


class Region(StrictModel):
    rpm_raw: tuple[int, int]
    load_raw: tuple[int, int] | None = None
    status: Literal["proposed", "qualified"]


class Regions(StrictModel):
    ordinary: Region
    override: Region

    @model_validator(mode="after")
    def _ordinary_bounds_load(self) -> Regions:
        if self.ordinary.load_raw is None:
            raise ValueError("the ordinary region needs load_raw bounds")
        return self


class XFormula(StrictModel):
    bfs_channel: str = Field(pattern=_SPEC)
    scaler_rom_map_table: str = Field(min_length=1)
    shift: int = Field(ge=0)
    cap: int = Field(ge=1)


class Acquisition(StrictModel):
    """Which memory windows the twin needs, and which must be read together.

    A tuple is only as simultaneous as its reads: the command and its three
    lookup inputs live in four windows, and on October 4 their nearest reads
    sat a median 0.9-1.5 s from each command sample (the fixture's
    ``accounting.input_pairing``), so no tuple fitted the skew. ``back_to_back`` names the
    windows a capture must read consecutively, within ``max_span_s``."""

    #: Window name (``data/dids.yaml`` ``window:``) -> the channels it carries.
    windows: dict[str, list[str]] = Field(min_length=1)
    back_to_back: list[str] = Field(min_length=2)
    max_span_s: float = Field(gt=0)
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _back_to_back_declared(self) -> Acquisition:
        unknown = [w for w in self.back_to_back if w not in self.windows]
        if unknown:
            raise ValueError(f"acquisition.back_to_back names undeclared windows: {unknown}")
        return self

    def window_of(self, channel: str) -> str | None:
        return next((w for w, specs in self.windows.items() if channel in specs), None)


class TwinDefinition(StrictModel):
    schema_version: Literal[1]
    name: Literal["target_equiv_ratio"]
    #: The application-model output this twin predicts (E05.1). Its blockers
    #: decide whether any residual is qualified.
    application_output: str = Field(min_length=1)
    program: Program
    table: TableRef
    inputs: Inputs
    map_identity: MapIdentity
    reference: Reference
    final_command: FinalCommand
    gates: Gates
    regions: Regions
    x_formula: XFormula
    acquisition: Acquisition

    @model_validator(mode="after")
    def _windows_cover_the_tuple(self) -> TwinDefinition:
        acquisition = self.acquisition
        needed = [
            *self.inputs.channels().values(),
            self.reference.channel,
            *self.map_identity.channels(),
            self.x_formula.bfs_channel,
        ]
        undeclared = [c for c in needed if acquisition.window_of(c) is None]
        if undeclared:
            raise ValueError(f"acquisition.windows declares no window for {undeclared}")
        tuple_windows = {
            acquisition.window_of(c)
            for c in [*self.inputs.channels().values(), self.reference.channel]
        }
        missing = sorted(
            w for w in tuple_windows if w is not None and w not in acquisition.back_to_back
        )
        if missing:
            raise ValueError(
                f"acquisition.back_to_back must include every tuple window; missing {missing}"
            )
        if acquisition.max_span_s > self.gates.max_acquisition_skew_s:
            raise ValueError(
                "acquisition.max_span_s cannot exceed gates.max_acquisition_skew_s: a "
                "back-to-back read slower than the skew can never yield a tuple"
            )
        return self

    def verified_revision(self, image_sha256: str) -> str | None:
        return next(
            (v.revision for v in self.program.verified_images if v.sha256 == image_sha256), None
        )


def load_twin_definition(profile_dir: Path) -> tuple[TwinDefinition, str]:
    """The profile's twin definition and the sha256 of its file (the
    decoder version every prediction carries). ``FileNotFoundError`` when the
    vehicle declares none. Cached by the file's identity
    (:func:`src.yaml_load.load_yaml_model`): **do not mutate** the instance."""
    loaded = load_yaml_model(profile_dir / TWIN_FILE, TwinDefinition)
    return loaded.model, loaded.sha256


__all__ = ["TWIN_FILE", "MapIdentity", "TwinDefinition", "load_twin_definition"]
