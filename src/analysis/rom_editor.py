"""The ROM Editor's preview and simulate, as pure functions (W09.1).

The dashboard's ROM Editor page edits the fuel chain of a ROM Library image
and runs the edit through the E08 simulator. Everything it does is here, on
plain data (image bytes, the library's ``revision_match`` dict, JSON-shaped
edits), so the route (W09.2), the workbench child and the tests run the same
code:

* :func:`preview_edits` -- the E08.1 edit spec the page's edits make, the
  candidate's provenance (cells old -> new, changed ranges, reach), the
  edited tables' after values, and ``levers`` (E09.14b): which lever the edit
  pulls and what blocks a number for each output, from
  :func:`src.analysis.rom_levers.classify_edit` (the strings
  ``tools/rom_sim.py inspect`` prints; this module words none of them). Cheap:
  the order of ``GET .../tables``, plus the simulator kit's load.
* :func:`simulate_edits` -- a stated rpm x load grid (E08.2), paired Monte
  Carlo draws (E08.3) and per-cell aggregation (E08.4), base vs candidate.
* :func:`simulate_cells` and :func:`scenario_template` -- that pipeline on a
  built design, the one copy this module and ``tools/rom_sim.py run`` both
  drive (R25.3); each assembles its own result document. The pieces the two
  drivers share around it are here once too (R30.5): the comparison
  (:func:`compare_images`), the candidate's trace identity
  (:func:`spec_candidate`, :func:`file_candidate`) and the learned state
  (:func:`learned_state`), which differs only by where its values come from
  (:data:`LEARNED_SOURCES`). The CLI's loader is
  :mod:`src.analysis.rom_sim_world`.
* :func:`run_job` -- the workbench child's entry point.

What it makes impossible rather than documented:

* **A GUI edit is an E08.1 edit.** The request's ``edits`` are
  :class:`~src.analysis.rom_edit_spec.Edit` dicts, wrapped in an
  :class:`~src.analysis.rom_edit_spec.EditSpec` by :func:`editor_spec`;
  every E08.1 refusal keeps its reason.
* **Editable is the map's word; simulatable is the simulator's.** A table
  takes an edit when ``rom_map.yaml`` says ``editable: true``
  (``table_not_editable``), and a slotted copy only in the slot the vehicle's
  ``fuel_comp_fit.yaml`` declares (:func:`editor_slot`; :data:`SIM_SLOT`, the
  ECM's cold-boot slot, where it declares none): the simulator runs that
  slot, the one ``tools/rom_sim.py`` runs too, so an edit to
  another slot is refused (``slot_not_simulated``) instead of showing
  ``not_reached`` everywhere. A single-copy table (``slot: null``) has no slot
  to miss. A vehicle with no simulator (no ``sim_kit.yaml``) still previews:
  the candidate is built from its map alone, ``levers`` is None and
  ``sim_base`` says ``sim_kit_undeclared``, so the preview never reads as
  "nothing blocks".
* **An exported edit touches only verified tables.** ``spec_yaml`` is what a
  caller keeps, and :func:`spec_yaml` refuses an edit to a table whose
  placement is not ``confidence: verified`` (``table_not_verified``). The
  preview and simulate answers carry ``spec_yaml: None`` then, and ``export``
  says why.
* **A preview's or simulation's candidate never leaves the simulator.** Its
  bytes are hashed and simulated, never returned, and its checksums are stale
  on purpose. What a caller keeps from either is the edit spec YAML
  (``spec_yaml``).
* **An export is the one way an edited image leaves** (:func:`export_edits`):
  checksummed (:meth:`~src.analysis.rom_targets.Checksums.write`), with its
  provenance (parent sha, spec hash and YAML, map hash, calibration id). It
  is refused when the image's calibration is not the map's
  (:data:`CALIBRATION_NOT_MAPPED`), when the parent's checksum fails
  (:data:`PARENT_CHECKSUM_FAILED`), and when an edited table is only inferred
  (``table_not_verified``). Nothing here stores it; the library does.
* **The simulator needs a recorded base** (``base_not_a_recorded_revision``):
  a grid design names its ``tune_revisions.yaml`` revision.
* **Nothing is defaulted.** :class:`SimRequest` has no field with a default:
  environment, learned state, candidate events, load basis, draws and seed
  are all stated (E08.2's ``environment_unstated``, E08.3's draws and seed).
  The timing output (E09.7) reads the HI DET latch and knock-control state,
  which nothing logs, so the request carries both (``high_det``,
  ``knock_control``) and a missing one is a 422 naming it. They are never
  typical values either (:data:`NEVER_TYPICAL_FIELDS`): a latch state is a
  condition of this run, and one filled in as "typical" would outlive the
  fault that set it.
* **Bounded before any work:** a grid over :data:`MAX_GRID_POINTS` cells
  (``grid_too_large``) or more than :data:`MAX_DRAWS` draws
  (``draws_too_many``) is refused before a design is built.
* **Refusals cross the process boundary as data.** The simulator's refusal
  classes take ``(reason, message)`` and do not survive pickling, so
  :func:`run_job` returns ``{"refused": {"kind", "reason", "message"}}``
  instead of raising them out of the child.

Nothing here, or anything it imports, can reach the ECU: see
``tests/test_rom_editor.py``'s clean-process import test.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    Field,
    StrictFloat,
    StrictInt,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from src.analysis.canary_program import map_of_image
from src.analysis.ecu_application import ApplicationModel, ApplicationModelRefusalError
from src.analysis.fuel_comp_inputs import FUEL_COMP_FILE, load_fuel_comp_declaration
from src.analysis.fuel_plant import FuelPlantRefusalError, plant_qualification
from src.analysis.paired_scenarios import LearnedState, PairedScenario, SimKit
from src.analysis.rom_edit_spec import (
    BaseImage,
    EditSpec,
    EditSpecRefusalError,
    build_candidate,
    build_untraced_candidate,
    load_candidate_file,
    parse_edit_spec,
)
from src.analysis.rom_effects import Candidate, EffectReport, RomEffectRefusalError, compare_roms
from src.analysis.rom_image import (
    ImageFormatError,
    checksum_verdict,
    map_applies,
    read_calibration_id,
    sha256_hex,
    table_values,
)
from src.analysis.rom_levers import classify_edit
from src.analysis.rom_map import ROM_MAP_FILE, RomMap, rom_map_sha256
from src.analysis.sim_cells import (
    CellTable,
    Grid,
    aggregate_cells,
    fuel_comp_axes,
    target_afr_axes,
)
from src.analysis.sim_contract import (
    EcuIdentity,
    PlantIdentity,
    SimulationRefusalError,
    load_contract,
)
from src.analysis.sim_design import (
    LoadBasis,
    SimDesign,
    SimDesignRefusalError,
    build_grid_design,
    require_base,
    summary,
)
from src.analysis.sim_montecarlo import (
    MODE,
    LoadedUncertainty,
    MonteCarloDesign,
    MonteCarloResult,
    load_sim_kit,
    run_monte_carlo,
)
from src.analysis.sim_timing import (
    KnockControl,
    TimingState,
    ignition_timing_block,
    ignition_timing_points,
)
from src.signals.fsm import PHYSICAL_LIMITS
from src.strict_model import FrozenStrictModel
from src.vehicle.tune_revisions import TuneRevisionRegistry
from src.yaml_load import load_yaml

#: Bump when a payload's meaning changes.
TOOL_VERSION = "1"
TOOL = "rom_editor"

#: The slot the editor edits on a vehicle that declares none (no
#: ``fuel_comp_fit.yaml``, so it cannot simulate: a design reads the
#: declaration): the one the ECM runs after a cold boot. A vehicle that declares
#: a ``map_slot`` edits and simulates that one (:func:`editor_slot`).
SIM_SLOT = 1
SLOT_SOURCE: Literal["default_slot"] = "default_slot"
#: Grid cells and draws a simulate request may ask for (W09.6 measures them).
MAX_GRID_POINTS = 1024
MAX_DRAWS = 2000
#: The stated trims are percentages as J1979 PIDs 0x06 and 0x07 report them
#: (the contract's ``observed_as`` for ``stft_b1``/``ltft_b1``): a trim outside
#: that decode's bounds is no state the ECU can be in.
STFT_LIMIT = PHYSICAL_LIMITS["obd:SHORT_FUEL_TRIM_1"]
LTFT_LIMIT = PHYSICAL_LIMITS["obd:LONG_FUEL_TRIM_1"]

#: Where a run's learned state comes from: the ROM Editor's request states all
#: five quantities; ``tools/rom_sim.py run`` states the two trims by flag and
#: holds the rest (:data:`LEARNED_HELD`).
LearnedOrigin = Literal["rom_editor", "cli"]
#: The ``source`` every :class:`LearnedState` names, by where it came from: the
#: one way the two drivers' paired scenarios differ (R30.5).
LEARNED_SOURCES: dict[LearnedOrigin, str] = {
    "rom_editor": "stated: ROM Editor",
    "cli": "cli: trims stated by --stft-pct and --ltft-pct",
}
#: The learned state a CLI run starts from, besides the trims it states: held
#: equal under both ROMs (the contract's own wording for the closed throttle
#: position and idle air) and purge off (the contract's: purge scheduling is not
#: modelled). ``tools/rom_sim.py`` records it in result.json.
LEARNED_HELD: dict[str, float] = {
    "throttle_closed_learned": 0.0,
    "idle_air_learned": 0.0,
    "evap_purge_area": 0.0,
}
#: The :class:`TimingState` says where it came from too (``tools/rom_sim.py``
#: says ``cli: ...``).
TIMING_SOURCE = "stated: ROM Editor"
#: Why a base that is not a flashed revision cannot be simulated.
BASE_NOT_RECORDED = "base_not_a_recorded_revision"
#: Why a vehicle with no ``sim_kit.yaml`` previews without a simulator.
SIM_KIT_UNDECLARED = "sim_kit_undeclared"
#: Why an image of CANary's own ROM previews without one: the simulator models the
#: program with UpRev's map slots.
SIM_OTHER_PROGRAM = "sim_other_program"
#: Why an edit's spec cannot be exported.
TABLE_NOT_VERIFIED = "table_not_verified"
#: Why an image cannot be exported: the map does not describe its calibration.
CALIBRATION_NOT_MAPPED = "calibration_not_mapped"
#: Why an image cannot be exported: its own checksum words are wrong.
PARENT_CHECKSUM_FAILED = "parent_checksum_failed"

#: The child's job kinds (W09.2 dispatches ``rom_sim``).
JOB_KINDS: tuple[str, ...] = ("rom_sim", "rom_preview")

#: The refusal classes :func:`run_job` returns as data, most specific first
#: (an :class:`EditSpecRefusalError` is a :class:`RomEffectRefusalError`).
REFUSALS: tuple[tuple[type[ValueError], str], ...] = (
    (EditSpecRefusalError, "edit_spec"),
    (RomEffectRefusalError, "rom_effect"),
    (SimDesignRefusalError, "sim_design"),
    (SimulationRefusalError, "simulation"),
    # Same (reason, message) signature, same pickling trap, raised from the plant
    # and the application model beneath the paired run.
    (FuelPlantRefusalError, "fuel_plant"),
    (ApplicationModelRefusalError, "application_model"),
    # A plain ValueError carrying only its message (no reason of its own).
    (ImageFormatError, "image_format"),
)

_REFUSAL_TYPES = tuple(cls for cls, _ in REFUSALS)

_SPEC_HEADER = (
    "# CANary ROM Editor edit spec (E08.1). A simulation input only: the candidate it\n"
    "# makes is never a flashable image. Runs through the simulator CLI (E08.5).\n"
)


# -- the base -------------------------------------------------------------------------------


def library_base(
    image: bytes, revision_match: Mapping[str, Any], *, sha256: str | None = None
) -> BaseImage:
    """A ROM Library image as an E08.1 base.

    A ``matched`` entry is its revision (``source: revision``), so the spec
    names ``{revision: R}`` and resolves through ``tune_revisions.yaml`` on
    any machine. Anything else (``reference``, ``unrecognised``, ``unknown``)
    is the library file by its plain sha256. ``sha256``, when given (the
    library key), must be the bytes' own (``image_hash_mismatch``)."""
    digest = sha256_hex(image)
    if sha256 is not None and sha256 != digest:
        raise EditSpecRefusalError(
            "image_hash_mismatch", f"the image bytes are {digest}, not the library's {sha256}"
        )
    file_name = f"{digest}.bin"
    if revision_match.get("status") == "matched":
        revision = revision_match.get("revision")
        if not isinstance(revision, str) or not revision:
            raise EditSpecRefusalError(
                "revision_match_invalid", f"a matched entry names no revision: {revision_match}"
            )
        return BaseImage(
            image=image,
            identity={
                "source": "revision",
                "revision": revision,
                "file": file_name,
                "image_sha256": digest,
                "image_format": "plain",
                "container_sha256": None,
            },
        )
    return BaseImage(
        image=image,
        identity={
            "source": "file",
            "revision": None,
            "file": file_name,
            "image_sha256": digest,
            "image_format": "plain",
            "container_sha256": None,
        },
    )


def _base_ref(base: BaseImage) -> dict[str, Any]:
    if base.identity.get("source") == "revision":
        return {"revision": base.identity["revision"]}
    return {"file": base.identity["file"], "sha256": base.image_sha256}


def sim_base(revision_match: Mapping[str, Any], *, kit_reason: str | None = None) -> dict[str, Any]:
    """Whether the base can be simulated, and why not. ``kit_reason`` is why
    the vehicle has no simulator at all (:data:`SIM_KIT_UNDECLARED`), which
    outranks anything about the base."""
    status = revision_match.get("status")
    recorded = status == "matched" and bool(revision_match.get("revision"))
    ok = recorded and kit_reason is None
    return {
        "ok": ok,
        "status": status,
        "revision": revision_match.get("revision") if recorded else None,
        "reason": None if ok else kit_reason or BASE_NOT_RECORDED,
    }


# -- the edit spec --------------------------------------------------------------------------


def declared_slot(profile_dir: Path) -> int | None:
    """The map slot the vehicle's ``fuel_comp_fit.yaml`` declares the ECM runs,
    or None when it declares none."""
    profile_dir = Path(profile_dir)
    if not (profile_dir / FUEL_COMP_FILE).is_file():
        return None
    return load_fuel_comp_declaration(profile_dir).program.map_slot


def editor_slot(profile_dir: Path) -> int:
    """The slot the editor edits, previews and simulates: the declared one
    (:func:`declared_slot`, the slot ``tools/rom_sim.py`` runs too), else
    :data:`SIM_SLOT` on a vehicle that declares none and so cannot simulate."""
    declared = declared_slot(profile_dir)
    return SIM_SLOT if declared is None else declared


def with_sim_slot(tables: list[dict[str, Any]], slot: int) -> list[dict[str, Any]]:
    """``tables`` (:func:`~src.analysis.rom_image.table_values` entries), each
    carrying ``sim_slot``: the slot this vehicle's editor edits and simulator
    runs (:func:`editor_slot`). The page compares a copy's ``slot`` with it, so
    it never holds a slot of its own to disagree with the server's."""
    return [{**table, "sim_slot": slot} for table in tables]


def _editable(spec: EditSpec, rom_map: RomMap, slot: int) -> None:
    """The tables the map marks ``editable``, a slotted one in ``slot`` only. The
    slot is checked first: a table's other-slot placement
    (``fuel_targets_maps_2_5``) and K in slot 3 are the same refusal, an edit
    the simulator would never read. An id the map lacks is left to
    resolution's ``table_unknown``."""
    editable = sorted(table.id for table in rom_map.tables if table.editable)
    for index, edit in enumerate(spec.edits):
        if edit.slot is not None and edit.slot != slot:
            raise EditSpecRefusalError(
                "slot_not_simulated",
                f"edit {index} ({edit.table} slot {edit.slot}): the simulator runs slot "
                f"{slot} ({SLOT_SOURCE}: {FUEL_COMP_FILE}'s map_slot, else the slot the ECM "
                "runs after a cold boot), so an edit to another slot reaches nothing it computes",
            )
        try:
            table = rom_map.table(edit.table)
        except KeyError:
            continue
        if not table.editable:
            raise EditSpecRefusalError(
                "table_not_editable",
                f"edit {index}: {edit.table!r} is not editable; rom_map.yaml marks {editable}",
            )


def editor_spec(base: BaseImage, label: str, edits: Any, rom_map: RomMap, *, slot: int) -> EditSpec:
    """The page's ``edits`` on ``base`` as an E08.1 spec, through
    :func:`parse_edit_spec` (its refusals keep their names), refused before
    resolution when an edit is to a table ``rom_map`` does not mark editable
    or to a slot other than ``slot`` (:func:`editor_slot`)."""
    spec = parse_edit_spec(
        {"schema_version": 1, "base": _base_ref(base), "label": label, "edits": edits}
    )
    _editable(spec, rom_map, slot)
    return spec


def _unverified(spec: EditSpec, rom_map: RomMap) -> list[str]:
    """The edited tables whose placement is not ``confidence: verified``."""
    ids = dict.fromkeys(edit.table for edit in spec.edits)
    return [i for i in ids if rom_map.table(i).confidence != "verified"]


def spec_yaml(spec: EditSpec, rom_map: RomMap) -> str:
    """The spec as the YAML a caller downloads: :func:`load_edit_spec` gives
    back the same :meth:`EditSpec.sha256`. Refused (``table_not_verified``)
    when an edit is to a table ``rom_map`` has not verified: an exported spec
    outlives the page, and an inferred placement may be the wrong bytes."""
    unverified = _unverified(spec, rom_map)
    if unverified:
        raise EditSpecRefusalError(
            TABLE_NOT_VERIFIED,
            f"{unverified} {'is' if len(unverified) == 1 else 'are'} not confidence: verified "
            "in rom_map.yaml; an edit to an inferred table can be previewed, never exported",
        )
    body = yaml.safe_dump(
        spec.model_dump(mode="json", exclude_none=True), sort_keys=False, allow_unicode=True
    )
    return _SPEC_HEADER + body


def spec_export(spec: EditSpec, rom_map: RomMap) -> dict[str, Any]:
    """``spec_yaml`` and ``export`` for an answer: the YAML, or None and why
    (``{"ok", "reason", "message", "tables"}``, ``tables`` the unverified ids)."""
    try:
        text = spec_yaml(spec, rom_map)
    except EditSpecRefusalError as exc:
        if exc.reason != TABLE_NOT_VERIFIED:
            raise
        return {
            "spec_yaml": None,
            "export": {
                "ok": False,
                "reason": exc.reason,
                "message": exc.message,
                "tables": _unverified(spec, rom_map),
            },
        }
    return {
        "spec_yaml": text,
        "export": {"ok": True, "reason": None, "message": None, "tables": []},
    }


# -- shared ---------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _EditContext:
    rom_map: RomMap
    model: ApplicationModel
    model_sha256: str

    @classmethod
    def of(cls, kit: SimKit) -> _EditContext:
        return cls(kit.rom_map, kit.model, kit.model_sha256)


def _sim_kit(profile_dir: Path, kit: SimKit | None) -> SimKit:
    """The kit an edit resolves, traces and is classified through: the
    caller's (tests on a synthetic image), else the simulator's own, the one
    ``sim_kit.yaml`` declares (:func:`load_sim_kit`, the loader
    ``tools/rom_sim.py`` and :func:`simulate_edits` use)."""
    return kit if kit is not None else load_sim_kit(profile_dir).kit


def _preview_kit(
    image: bytes, profile_dir: Path, kit: SimKit | None
) -> tuple[SimKit | None, RomMap, str | None]:
    """The kit a preview traces through, and the map that reads the image. No kit, and
    why, when the vehicle declares no simulator (:data:`SIM_KIT_UNDECLARED`) or it is for
    another program than the image's (:data:`SIM_OTHER_PROGRAM`). Only those degrade: a
    kit that is declared and broken is still refused by name."""
    if kit is not None:
        return kit, kit.rom_map, None
    rom_map = map_of_image(image, profile_dir)
    try:
        kit = _sim_kit(profile_dir, None)
        if rom_map.calibration_ids == kit.rom_map.calibration_ids:
            return kit, kit.rom_map, None
        return None, rom_map, SIM_OTHER_PROGRAM
    except SimulationRefusalError as exc:
        if exc.reason != SIM_KIT_UNDECLARED:
            raise
        return None, rom_map, SIM_KIT_UNDECLARED


def compare_images(
    base_image: bytes, candidate_image: bytes, kit: SimKit, *, slot: int, in_mode: bool
) -> EffectReport:
    """``compare_roms`` on the two images on ``slot``, named :data:`SLOT_SOURCE`.

    With ``in_mode``, under the run's contract mode, as the simulator's
    ``rom_report`` has it: where a quantity the mode holds fixed makes an output
    ``unevaluable``, this is the report that says so (the preview's levers, the
    cell table's effects, ``tools/rom_sim.py inspect``'s ``in_run_mode``).
    Without, the plain structural reach (``inspect``'s ``reached``). The one
    comparison both drivers make (R30.5)."""
    in_run_mode: dict[str, Any] = {"contract": kit.contract, "mode": MODE} if in_mode else {}
    return compare_roms(
        base_image,
        candidate_image,
        kit.rom_map,
        kit.model,
        kit.model_sha256,
        base_slot=slot,
        candidate_slot=slot,
        slot_source=SLOT_SOURCE,
        **in_run_mode,
    )


def _traced_on(ctx: SimKit | _EditContext, slot: int) -> dict[str, Any]:
    """What a candidate is traced through: the kit's application model, on
    ``slot``, named :data:`SLOT_SOURCE` (an edit spec and an edited image alike)."""
    return {
        "model": ctx.model,
        "model_sha256": ctx.model_sha256,
        "slot": slot,
        "slot_source": SLOT_SOURCE,
    }


def spec_candidate(
    spec: EditSpec, ctx: SimKit | _EditContext, base: BaseImage, *, slot: int
) -> Candidate:
    """The candidate an E08.1 edit spec makes on ``base``, traced on ``slot``."""
    return build_candidate(spec, ctx.rom_map, base, **_traced_on(ctx, slot))


def file_candidate(path: Path, kit: SimKit, base: BaseImage, *, slot: int) -> Candidate:
    """An already edited image (e.g. saved from UpRev) as the candidate on
    ``base``, traced on ``slot`` as :func:`spec_candidate` traces a spec's."""
    return load_candidate_file(path, kit.rom_map, base=base, **_traced_on(kit, slot))


def _candidate(
    base: BaseImage, spec: EditSpec, ctx: _EditContext, *, slot: int
) -> tuple[bytes, dict[str, Any]]:
    made = spec_candidate(spec, ctx, base, slot=slot)
    return made.image, made.provenance


# -- preview --------------------------------------------------------------------------------


def preview_edits(
    image: bytes,
    revision_match: Mapping[str, Any],
    label: str,
    edits: Any,
    profile_dir: Path,
    *,
    sha256: str | None = None,
    kit: SimKit | None = None,
) -> dict[str, Any]:
    """The spec, the candidate's provenance, the edited tables' after values,
    and ``levers``: which lever the edit pulls and what blocks a number for
    each output (E09.14b). ``levers`` is
    :meth:`~src.analysis.rom_levers.LeverClassification.to_dict` of
    :func:`~src.analysis.rom_levers.classify_edit` on the comparison the run
    would use, built the way ``tools/rom_sim.py inspect`` builds it, so
    ``levers["messages"]`` is the CLI's text for the same edit and nothing
    here words it. ``kit`` replaces the profile's simulator kit (tests on a
    synthetic image).

    A vehicle with no ``sim_kit.yaml``, and an image of CANary's own ROM, preview from
    the map alone (:func:`~src.analysis.rom_edit_spec.build_untraced_candidate`):
    ``provenance["effect"]`` and ``levers`` are None and ``sim_base`` says
    :data:`SIM_KIT_UNDECLARED` or :data:`SIM_OTHER_PROGRAM`. ``spec_yaml`` is None when
    an edited table is not verified, and ``export`` says why (:func:`spec_export`)."""
    profile_dir = Path(profile_dir)
    base = library_base(image, revision_match, sha256=sha256)
    kit, rom_map, kit_reason = _preview_kit(image, profile_dir, kit)
    slot = editor_slot(profile_dir)
    spec = editor_spec(base, label, edits, rom_map, slot=slot)
    levers: dict[str, Any] | None = None
    if kit is None:
        made = build_untraced_candidate(spec, rom_map, base)
        candidate_image, provenance = made.image, made.provenance
    else:
        candidate_image, provenance = _candidate(base, spec, _EditContext.of(kit), slot=slot)
        levers = classify_edit(
            compare_images(base.image, candidate_image, kit, slot=slot, in_mode=True),
            rom_map=kit.rom_map,
            model=kit.model,
            contract=kit.contract,
            qualification=plant_qualification(kit.plant),
            cells=provenance["cells"],
        ).to_dict()
    edited = {(e.table, e.slot) for e in spec.edits}
    return {
        "tool": TOOL,
        "tool_version": TOOL_VERSION,
        "spec": spec.model_dump(mode="json"),
        **spec_export(spec, rom_map),
        "spec_sha256": spec.sha256(),
        "candidate_sha256": sha256_hex(candidate_image),
        "provenance": provenance,
        "tables": with_sim_slot(
            [t for t in table_values(candidate_image, rom_map) if (t["id"], t["slot"]) in edited],
            slot,
        ),
        "levers": levers,
        "sim_base": sim_base(revision_match, kit_reason=kit_reason),
    }


# -- export ---------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ExportedImage:
    """An edited, checksummed image and where it came from."""

    image: bytes
    provenance: dict[str, Any]


def export_edits(
    image: bytes,
    revision_match: Mapping[str, Any],
    label: str,
    edits: Any,
    profile_dir: Path,
    *,
    sha256: str | None = None,
) -> ExportedImage:
    """The edits applied to ``image`` with its checksum words rewritten, for
    the library to store. Refused, in this order, when the map does not
    describe the image's calibration (:data:`CALIBRATION_NOT_MAPPED`), when
    the parent's own checksum fails (:data:`PARENT_CHECKSUM_FAILED`: new words
    over a faulty image would hide the fault), and by every refusal of
    :func:`editor_spec` and :func:`spec_yaml` (``table_not_editable``,
    ``slot_not_simulated``, ``table_not_verified``, ...). Needs the map only:
    nothing here simulates, so a vehicle without a simulator exports too.

    ``provenance``: ``parent_sha256``, ``parent`` (the base's identity),
    ``spec_sha256`` and ``spec_yaml``, ``rom_map`` (profile, file, sha256),
    ``calibration_id``, ``checksums`` (the parent's words and the written
    ones), ``cells`` (old -> new raw) and ``image_sha256``."""
    profile_dir = Path(profile_dir)
    base = library_base(image, revision_match, sha256=sha256)
    rom_map = map_of_image(image, profile_dir)
    calibration_id = read_calibration_id(image, rom_map)
    unmapped = map_applies(calibration_id, rom_map)
    if unmapped is not None:
        raise EditSpecRefusalError(
            CALIBRATION_NOT_MAPPED,
            f"{unmapped}; {ROM_MAP_FILE} describes {rom_map.calibration_ids}, so its offsets "
            "are not this image's",
        )
    verdict = checksum_verdict(image, rom_map.checksums)
    if not verdict["ok"]:
        raise EditSpecRefusalError(
            PARENT_CHECKSUM_FAILED,
            f"the parent image's checksum fails ({verdict['reason']}; stored "
            f"{verdict['stored']}, computed {verdict['computed']}): new words over it would "
            "hide the fault",
        )
    spec = editor_spec(base, label, edits, rom_map, slot=editor_slot(profile_dir))
    text = spec_yaml(spec, rom_map)
    made = build_untraced_candidate(spec, rom_map, base)
    written = rom_map.checksums.write(made.image)
    if read_calibration_id(written.rom, rom_map) != calibration_id:
        raise EditSpecRefusalError(
            CALIBRATION_NOT_MAPPED, "the edits changed the image's calibration id"
        )
    parent_sum, parent_xor = rom_map.checksums.stored(image)
    return ExportedImage(
        image=written.rom,
        provenance={
            "tool": TOOL,
            "tool_version": TOOL_VERSION,
            "kind": "rom_editor_export",
            "label": spec.label,
            "parent_sha256": base.image_sha256,
            "parent": dict(base.identity),
            "spec_sha256": spec.sha256(),
            "spec_yaml": text,
            "rom_map": {
                "profile": profile_dir.name,
                "file": ROM_MAP_FILE,
                "sha256": rom_map_sha256(profile_dir),
            },
            "calibration_id": calibration_id,
            "checksums": {
                "algorithm": rom_map.checksums.algorithm,
                "parent": {"sum": f"0x{parent_sum:08X}", "xor": f"0x{parent_xor:08X}"},
                "written": {"sum": f"0x{written.total:08X}", "xor": f"0x{written.xor:08X}"},
            },
            "cells": made.provenance["cells"],
            "image_sha256": sha256_hex(written.rom),
        },
    )


def export_refusal(exc: ValueError) -> dict[str, Any] | None:
    """``{"kind", "reason", "message"}`` for a refusal :data:`REFUSALS` names,
    else None (the route re-raises it)."""
    if refusal_kind(exc) is None:
        return None
    refused: dict[str, Any] = _as_refused(exc)["refused"]
    return refused


# -- simulate -------------------------------------------------------------------------------

_Finite = Annotated[float, Field(allow_inf_nan=False)]


class SimRequest(FrozenStrictModel):
    """Everything a simulate states. No field has a default (W09 "Decisions")."""

    label: str = Field(min_length=1)
    #: E08.1 ``Edit`` dicts (``rom_edit_spec``), validated there.
    edits: list[dict[str, Any]]
    #: The aggregation axes (E08.4): Fuel Comp's own, or Target AFR's.
    grid: Grid
    rpm_edges: list[_Finite]
    #: In Fuel Comp's load axis decode units (% of the fill model's ceiling).
    load_edges: list[_Finite]
    load_basis: LoadBasis
    baro_kpa: _Finite
    iat_c: _Finite
    coolant_c: _Finite
    battery_v: _Finite
    #: A stated rail pressure, or the plant's working assumption, said so.
    rail_kpa: _Finite | Literal["working_assumption"]
    throttle_pct: _Finite
    pedal_flag: StrictInt = Field(ge=0, le=255)
    #: J1979 PID 0x06/0x07 percentages, within that decode's bounds
    #: (:data:`STFT_LIMIT`, :data:`LTFT_LIMIT`).
    stft_pct: _Finite = Field(ge=STFT_LIMIT.min, le=STFT_LIMIT.max)
    ltft_pct: _Finite = Field(ge=LTFT_LIMIT.min, le=LTFT_LIMIT.max)
    throttle_closed_learned: _Finite
    idle_air_learned: _Finite
    evap_purge_area: _Finite
    #: The ignition chain's two stated states (E09.7), which nothing logs:
    #: ``set`` is the HI DET latch 0xFFFF283F bit 6 (warm timing reads trim B,
    #: else A) and ``fallback`` is the knock controller's sensor-fault fallback
    #: 0xFFFF479D bit 7. ``fallback`` with ``clear`` is refused
    #: (``high_det_forced_by_ks_fault``: the KS fault sets the latch every pass
    #: in states 2-4 of 0x027CC4, [inferred] engine running); the other three
    #: pairings are states
    #: (:class:`~src.analysis.sim_timing.TimingState`).
    high_det: Literal["set", "clear"]
    knock_control: KnockControl
    #: ``none``: both ROMs start from the same learned state; ``ecu_reflash``:
    #: the flash resets what the contract says it resets on the candidate.
    candidate_events: Literal["none", "ecu_reflash"]
    draws: StrictInt = Field(ge=1)
    seed: StrictInt = Field(ge=0)

    @property
    def grid_points(self) -> int:
        return max(0, len(self.rpm_edges) - 1) * max(0, len(self.load_edges) - 1)

    @property
    def events(self) -> tuple[str, ...]:
        return () if self.candidate_events == "none" else (self.candidate_events,)

    @property
    def timing_state(self) -> TimingState:
        return TimingState(
            high_det=self.high_det == "set",
            knock_control=self.knock_control,
            source=TIMING_SOURCE,
        )


def _bounded(request: SimRequest) -> None:
    if request.grid_points > MAX_GRID_POINTS:
        raise SimulationRefusalError(
            "grid_too_large",
            f"{len(request.rpm_edges) - 1} x {len(request.load_edges) - 1} = "
            f"{request.grid_points} cells; at most {MAX_GRID_POINTS}",
        )
    if request.draws > MAX_DRAWS:
        raise SimulationRefusalError(
            "draws_too_many", f"{request.draws} draws; at most {MAX_DRAWS}"
        )


def _recorded(base: BaseImage) -> str:
    """The base's revision, or the refusal: a design names a recorded revision."""
    if base.identity.get("source") != "revision" or not base.identity.get("revision"):
        raise SimulationRefusalError(
            BASE_NOT_RECORDED,
            f"{base.label} is not a flashed revision in tune_revisions.yaml (a reference or "
            "unrecognised image): a grid design names the revision its base is, so this base "
            "can be previewed but not simulated",
        )
    return str(base.identity["revision"])


def _uncertainty(profile_dir: Path, kit: SimKit) -> LoadedUncertainty:
    """The uncertainty declaration of the kit's plant (E08.11: sim_kit.yaml
    names one per plant version; load_sim_kit checks it against the plant)."""
    return load_sim_kit(profile_dir, kit.plant.plant_version).uncertainty


@dataclasses.dataclass(frozen=True)
class LearnedValues:
    """A run's learned quantities before :func:`learned_state` names their
    source: :class:`LearnedState` minus ``source``. A :class:`SimRequest` states
    the same five fields itself."""

    stft_pct: float
    ltft_pct: float
    throttle_closed_learned: float
    idle_air_learned: float
    evap_purge_area: float


def cli_learned(stft_pct: float, ltft_pct: float) -> LearnedValues:
    """The CLI's learned values: the two trims it states, the rest :data:`LEARNED_HELD`."""
    return LearnedValues(float(stft_pct), float(ltft_pct), **LEARNED_HELD)


#: The trims every driver states; every other :class:`LearnedValues` field is
#: one the CLI holds at :data:`LEARNED_HELD`.
_STATED_TRIMS = frozenset({"stft_pct", "ltft_pct"})


def _check_learned_held() -> None:
    """Refuse, at import, a :class:`LearnedValues` field the CLI would not hold
    (or a held key that names no field). Without it the mismatch surfaces only
    as a TypeError at the first :func:`cli_learned` call (R30.5)."""
    fields = {f.name for f in dataclasses.fields(LearnedValues)}
    if set(LEARNED_HELD) != fields - _STATED_TRIMS:
        raise TypeError(
            "LEARNED_HELD and LearnedValues name different fields: "
            f"held {sorted(LEARNED_HELD)}, fields {sorted(fields - _STATED_TRIMS)} (R30.5)"
        )


_check_learned_held()


def learned_state(values: LearnedValues | SimRequest, *, origin: LearnedOrigin) -> LearnedState:
    """The :class:`LearnedState` both drivers' paired scenarios start from, with
    the ``source`` of its ``origin`` (:data:`LEARNED_SOURCES`): the editor passes
    its request, the CLI :func:`cli_learned`."""
    return LearnedState(
        stft_pct=values.stft_pct,
        ltft_pct=values.ltft_pct,
        throttle_closed_learned=values.throttle_closed_learned,
        idle_air_learned=values.idle_air_learned,
        evap_purge_area=values.evap_purge_area,
        source=LEARNED_SOURCES[origin],
    )


# -- the simulate pipeline (R25.3) ----------------------------------------------------------
#
# Two drivers run it: this module's simulate (the dashboard's ROM Editor) and
# ``tools/rom_sim.py run`` (the CLI). Each used to carry its own copy, with its
# own paired-scenario template, so a pipeline change had to be made twice and
# the two could disagree without anything noticing. Each caller still builds
# its own design, learned state and result document.


def scenario_template(
    kit: SimKit,
    base_sha256: str,
    candidate_sha256: str,
    *,
    slot: int,
    learned: LearnedState,
    candidate_events: tuple[str, ...],
) -> PairedScenario:
    """The paired scenario minus its points (the design gives them): both ROM
    identities on ``slot``, named :data:`SLOT_SOURCE`, the kit's plant, the
    caller's learned state and candidate events."""

    def identity(sha: str) -> EcuIdentity:
        return EcuIdentity(
            program_id=kit.model.program.id,
            image_sha256=sha,
            slot=slot,
            slot_source=SLOT_SOURCE,
        )

    return PairedScenario(
        mode=MODE,
        base=identity(base_sha256),
        candidate=identity(candidate_sha256),
        plant=PlantIdentity(
            version=kit.plant.plant_version,
            hardware_configuration=kit.plant.hardware_configuration,
        ),
        points=(),
        learned=learned,
        candidate_events=candidate_events,
    )


def _check_slot(profile_dir: Path, slot: int, template: PairedScenario) -> None:
    profile_dir = Path(profile_dir)
    declared = declared_slot(profile_dir)
    if declared is None:
        raise SimulationRefusalError(
            "slot_undeclared",
            f"{profile_dir.name} has no {FUEL_COMP_FILE}: no map slot is declared to simulate",
        )
    for what, given in (
        ("run", slot),
        ("base ROM's", template.base.slot),
        ("candidate ROM's", template.candidate.slot),
    ):
        if given != declared:
            raise SimulationRefusalError(
                "slot_not_simulated",
                f"the {what} slot is {given}, but {profile_dir.name}/{FUEL_COMP_FILE} declares "
                f"map_slot {declared}: both drivers simulate the declared slot",
            )


@dataclasses.dataclass(frozen=True)
class SimulatedCells:
    """What :func:`simulate_cells` computes; the caller assembles its document."""

    result: MonteCarloResult
    cells: CellTable
    #: :func:`~src.analysis.sim_timing.ignition_timing_block` with its
    #: ``points`` (:func:`~src.analysis.sim_timing.ignition_timing_points`).
    timing: dict[str, Any]


def simulate_cells(
    kit: SimKit,
    template: PairedScenario,
    design: SimDesign,
    base_image: bytes,
    candidate_image: bytes,
    uncertainty: LoadedUncertainty,
    *,
    profile_dir: Path,
    grid: Grid,
    slot: int,
    timing_state: TimingState | None,
    timing_coolant_c: float,
    all_timing_cells: bool,
    draws: int,
    seed: int,
) -> SimulatedCells:
    """Base vs candidate over ``design``: the paired Monte Carlo, aggregated
    into ``grid``'s cells, and the ignition timing block.

    Refuses a design built on another base (``require_base``) first, then
    the timing block's refusals (a trim edit with no stated timing state),
    both before the draws run. ``timing_coolant_c`` is the coolant the trim
    cells are read at and ``all_timing_cells`` whether every trim cell is
    listed or only the changed ones: each caller states its own.

    ``slot`` and both of the template's ROM identities must be the slot
    ``profile_dir`` declares (:func:`declared_slot`), else
    ``slot_not_simulated`` naming both; a vehicle that declares none is
    ``slot_undeclared``. The two drivers read the slot in different places
    (the editor through :func:`editor_slot`, the CLI from its
    ``fuel_comp_fit.yaml`` declaration), so this is where they cannot split."""
    require_base(design, template.base.image_sha256)
    _check_slot(profile_dir, slot, template)
    timing = ignition_timing_block(
        kit,
        base_image,
        candidate_image,
        timing_state,
        slot=slot,
        coolant_c=timing_coolant_c,
        all_cells=all_timing_cells,
    )
    result = run_monte_carlo(
        kit,
        template,
        MonteCarloDesign.from_sim_design(design),
        base_image,
        candidate_image,
        uncertainty,
        draws=draws,
        seed=seed,
    )
    effects = compare_images(base_image, candidate_image, kit, slot=slot, in_mode=True)
    axes = (
        fuel_comp_axes(kit, base_image, slot=slot)
        if grid == "fuel_comp"
        else target_afr_axes(kit, base_image, slot=slot)
    )
    cells = aggregate_cells(result, design, axes, effects=effects)
    timing["points"] = ignition_timing_points(
        kit, result, design, base_image, candidate_image, timing_state, slot=slot
    )
    return SimulatedCells(result=result, cells=cells, timing=timing)


def _grid_design(
    request: SimRequest,
    revision: str,
    profile_dir: Path,
    registry: TuneRevisionRegistry | None,
    plant_version: str | None = None,
) -> SimDesign:
    return build_grid_design(
        request.rpm_edges,
        request.load_edges,
        profile_dir=profile_dir,
        base_revision=revision,
        load_basis=request.load_basis,
        baro_kpa=request.baro_kpa,
        iat_c=request.iat_c,
        coolant_c=request.coolant_c,
        battery_v=request.battery_v,
        rail_kpa=request.rail_kpa,
        throttle_pct=request.throttle_pct,
        pedal_flag=request.pedal_flag,
        plant_version=plant_version,
        registry=registry,
    )


def _simulate(
    base: BaseImage,
    candidate_image: bytes,
    candidate_provenance: Mapping[str, Any],
    request: SimRequest,
    *,
    kit: SimKit,
    profile_dir: Path,
    registry: TuneRevisionRegistry | None = None,
) -> dict[str, Any]:
    """Base vs ``candidate_image`` over the request's grid. Private: the
    candidate is whatever bytes it is given, so the negative control (the
    base's own bytes, which E08.1 refuses as a no-op spec) can run through
    the same path :func:`simulate_edits` uses."""
    revision = _recorded(base)
    _bounded(request)
    design = _grid_design(request, revision, profile_dir, registry, kit.plant.plant_version)
    require_base(design, base.image_sha256)
    slot = editor_slot(profile_dir)
    template = scenario_template(
        kit,
        base.image_sha256,
        sha256_hex(candidate_image),
        slot=slot,
        learned=learned_state(request, origin="rom_editor"),
        candidate_events=request.events,
    )
    # The request states the HI DET latch and knock control (module docstring),
    # so a trim edit simulates; the cells are read at the request's coolant, the
    # one every design point carries.
    simulated = simulate_cells(
        kit,
        template,
        design,
        base.image,
        candidate_image,
        _uncertainty(profile_dir, kit),
        profile_dir=profile_dir,
        grid=request.grid,
        slot=slot,
        timing_state=request.timing_state,
        timing_coolant_c=request.coolant_c,
        all_timing_cells=False,
        draws=request.draws,
        seed=request.seed,
    )
    result, cells, timing = simulated.result, simulated.cells, simulated.timing
    assert design.grid is not None
    return {
        "tool": TOOL,
        "tool_version": TOOL_VERSION,
        "label": result.label,
        "synthetic": result.synthetic,
        # The result's caveats, unchanged and first.
        "caveats": list(result.caveats),
        # The design's own assumptions are in here, "design: "-prefixed (E08.10);
        # `design` carries no second copy of them.
        "assumptions": list(result.assumptions),
        "unresolved": list(result.unresolved),
        "inert_parameters": list(result.inert_parameters),
        "coverage": dict(result.coverage),
        "outcome": result.outcome,
        "learned_state": result.learned_state,
        "provenance": result.provenance,
        "design": {
            **summary(design),
            "grid": design.grid.model_dump(mode="json"),
        },
        "candidate": dict(candidate_provenance),
        "cells": cells.to_dict(),
        "ignition_timing": timing,
        "spec_yaml": None,
        "export": None,
    }


def simulate_edits(
    image: bytes,
    revision_match: Mapping[str, Any],
    request: SimRequest,
    profile_dir: Path,
    *,
    sha256: str | None = None,
    kit: SimKit | None = None,
    registry: TuneRevisionRegistry | None = None,
) -> dict[str, Any]:
    """The request's edits on a recorded base, simulated over its grid.

    Refuses a base that is not a matched revision, then an oversized grid or
    draw count, before any work. ``kit`` and ``registry`` replace the
    profile's (tests on a synthetic image state its registry entry)."""
    profile_dir = Path(profile_dir)
    base = library_base(image, revision_match, sha256=sha256)
    if revision_match.get("status") != "matched":
        raise SimulationRefusalError(
            BASE_NOT_RECORDED,
            f"revision_match is {revision_match.get('status')!r}: only a flashed revision in "
            "tune_revisions.yaml can be simulated (the page still previews the edits)",
        )
    _recorded(base)
    _bounded(request)
    replaced, kit = kit, _sim_kit(profile_dir, kit)
    if replaced is None:
        own, modeled = map_of_image(image, profile_dir).calibration_ids, kit.rom_map.calibration_ids
        if own != modeled:
            raise SimulationRefusalError(
                SIM_OTHER_PROGRAM,
                f"the image is calibration {', '.join(own)}, CANary's own ROM; the simulator "
                f"models {', '.join(modeled)} (the page still previews the edits)",
            )
    slot = editor_slot(profile_dir)
    spec = editor_spec(base, request.label, request.edits, kit.rom_map, slot=slot)
    candidate_image, provenance = _candidate(base, spec, _EditContext.of(kit), slot=slot)
    out = _simulate(
        base,
        candidate_image,
        provenance,
        request,
        kit=kit,
        profile_dir=profile_dir,
        registry=registry,
    )
    out.update(spec_export(spec, kit.rom_map))
    out["spec_sha256"] = spec.sha256()
    return out


# -- typical values -------------------------------------------------------------------------

#: ``<profile>/sim_typical_values.yaml``: the vehicle's typical stated values (W09.11).
TYPICAL_VALUES_FILE = "sim_typical_values.yaml"
#: The SimRequest fields the form's "Fill typical values" button may fill: the stated
#: environment and the learned state, vehicle facts. Twelve of the twenty-three.
TYPICAL_FIELDS: tuple[str, ...] = (
    "baro_kpa",
    "iat_c",
    "coolant_c",
    "battery_v",
    "rail_kpa",
    "throttle_pct",
    "pedal_flag",
    "stft_pct",
    "ltft_pct",
    "throttle_closed_learned",
    "idle_air_learned",
    "evap_purge_area",
)
#: The rest describe this experiment, this base or this run, never the vehicle: the
#: button never fills them, and a typical-values file naming one is refused.
#:
#: ``high_det`` and ``knock_control`` (E09.7) are in this group on purpose, and the
#: evidence is the reason. They are live ECU states, not constants of the vehicle: on
#: 2026-10-08 a RAM read found HI DET set (0xFFFF283F = 0x40) and knock control in
#: fallback (0xFFFF13FE = 0xFB00, the KS1 fault, P0328), and both clear when KS1 is
#: repaired. A typical value would keep answering "set / fallback" after that, and a
#: ``set`` default makes every trim A edit read as "no change" (the ECM reads trim B
#: while the latch is set). They are also the experiment's own condition: trim A is
#: only read with the latch clear and trim B only with it set, so "what would this
#: edit do after the KS1 repair?" is a run with ``clear`` / ``active``. The operator
#: states both every run, and the page remembers neither.
NEVER_TYPICAL_FIELDS: tuple[str, ...] = (
    "label",
    "edits",
    "grid",
    "rpm_edges",
    "load_edges",
    "load_basis",
    "high_det",
    "knock_control",
    "candidate_events",
    "draws",
    "seed",
)


def _field_check(name: str) -> TypeAdapter[Any]:
    """The SimRequest field's own type and bounds, as a validator for one value."""
    info = SimRequest.model_fields[name]
    annotation: Any = info.annotation
    if info.metadata:
        annotation = Annotated[(annotation, *info.metadata)]
    return TypeAdapter(annotation)


_FIELD_CHECKS: dict[str, TypeAdapter[Any]] = {name: _field_check(name) for name in TYPICAL_FIELDS}


#: What a declared value is. ``typical``: a sourced figure for the vehicle.
#: ``placeholder``: a number the simulator reads nowhere today, filled only so the
#: form can run; the page tags it ``placeholder``, never ``typical``, so it cannot
#: pass for a measurement, and a test fails the moment any code reads it.
TypicalKind = Literal["typical", "placeholder"]
TYPICAL_KINDS: tuple[str, ...] = ("typical", "placeholder")


class TypicalValue(FrozenStrictModel):
    """One typical value, what kind it is, and where it comes from. No source, no
    value; no declared kind, no value."""

    #: Strict: a quoted "81" or a bare `true` is not a number a form can be filled with.
    value: StrictFloat | StrictInt | Literal["working_assumption"]
    kind: TypicalKind
    source: str = Field(min_length=1)

    @field_validator("source")
    @classmethod
    def _source_is_text(cls, source: str) -> str:
        if not source.strip():
            raise ValueError("is blank")
        return source

    @model_validator(mode="after")
    def _placeholder_says_so(self) -> TypicalValue:
        if self.kind == "placeholder" and "placeholder" not in self.source.lower():
            raise ValueError("a placeholder's source must say it is a placeholder")
        return self


class TypicalLeftEmpty(FrozenStrictModel):
    """A fillable field the vehicle declares no typical value for, and why."""

    reason: str = Field(min_length=1)

    @field_validator("reason")
    @classmethod
    def _reason_is_text(cls, reason: str) -> str:
        if not reason.strip():
            raise ValueError("is blank")
        return reason


class TypicalValuesDeclaration(FrozenStrictModel):
    """``sim_typical_values.yaml``: every fillable field is a sourced value or an
    explicit, reasoned omission, so the page can always say what it left empty."""

    schema_version: Literal[1]
    values: dict[str, TypicalValue]
    left_empty: dict[str, TypicalLeftEmpty]

    @model_validator(mode="after")
    def _declared(self) -> TypicalValuesDeclaration:
        for name in (*self.values, *self.left_empty):
            if name in NEVER_TYPICAL_FIELDS:
                raise ValueError(
                    f"{name} is never filled by the typical-values button (it describes this "
                    "experiment, not the vehicle)"
                )
            if name not in TYPICAL_FIELDS:
                raise ValueError(f"{name!r} is not a SimRequest field a typical value may fill")
        for name in self.values.keys() & self.left_empty.keys():
            raise ValueError(f"{name} is declared both as a value and as left empty")
        for name in TYPICAL_FIELDS:
            if name not in self.values and name not in self.left_empty:
                raise ValueError(
                    f"{name} is neither a sourced value nor listed under left_empty with a reason"
                )
        for name, declared in self.values.items():
            value = declared.value
            if isinstance(value, bool):
                raise ValueError(f"{name}: {value!r} is not a number")
            try:
                _FIELD_CHECKS[name].validate_python(value, strict=True)
            except ValidationError as exc:
                raise ValueError(
                    f"{name}: {value!r} is not a valid {name} ({exc.errors()[0]['msg']})"
                ) from exc
        return self


def typical_values(profile_dir: Path) -> dict[str, Any]:
    """The vehicle's typical stated values, for the Simulate form's "Fill typical
    values" button: ``{profile, file, file_sha256, values: {field: {value, kind,
    source}}, left_empty: {field: {reason}}}``, fields in :data:`TYPICAL_FIELDS`
    order. ``kind`` is ``typical`` or ``placeholder`` (:data:`TYPICAL_KINDS`).

    Refused by name as :class:`SimulationRefusalError` (data in the child, a 409 on
    the route): ``typical_values_undeclared`` when the profile has no file, and
    ``typical_values_invalid`` when it fails the schema (an unsourced value, an
    unknown or never-typical field, a value the SimRequest would refuse, a fillable
    field neither declared nor reasoned away). Nothing is assumed in their place."""
    profile_dir = Path(profile_dir)
    path = profile_dir / TYPICAL_VALUES_FILE
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        raise SimulationRefusalError(
            "typical_values_undeclared",
            f"{profile_dir.name} has no {TYPICAL_VALUES_FILE}: this vehicle declares no typical "
            "values, and none are assumed",
        ) from exc
    try:
        declared = TypicalValuesDeclaration.model_validate(load_yaml(raw))
    except (yaml.YAMLError, ValidationError) as exc:
        problems = (
            [
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" if e["loc"] else e["msg"]
                for e in exc.errors()
            ]
            if isinstance(exc, ValidationError)
            else [str(exc)]
        )
        raise SimulationRefusalError(
            "typical_values_invalid", f"{TYPICAL_VALUES_FILE}: " + "; ".join(problems)
        ) from exc
    return {
        "profile": profile_dir.name,
        "file": TYPICAL_VALUES_FILE,
        "file_sha256": sha256_hex(raw),
        "values": {
            name: {
                "value": declared.values[name].value,
                "kind": declared.values[name].kind,
                "source": declared.values[name].source,
            }
            for name in TYPICAL_FIELDS
            if name in declared.values
        },
        "left_empty": {
            name: {"reason": declared.left_empty[name].reason}
            for name in TYPICAL_FIELDS
            if name in declared.left_empty
        },
    }


# -- the workbench child --------------------------------------------------------------------


def refusal_kind(exc: BaseException) -> str | None:
    """The refusal class's kind name, or ``None`` when ``exc`` is not one."""
    for cls, kind in REFUSALS:
        if isinstance(exc, cls):
            return kind
    return None


def current_contract_sha256(profile_dir: Path) -> tuple[str | None, str | None]:
    """``(sha256 of the profile's simulator contract file, None)``, or ``(None,
    why)`` when the vehicle has no contract or it does not load. The sha a
    saved run is compared with (W09.7): a run made under another contract is
    shown with a note, never hidden."""
    try:
        return load_contract(Path(profile_dir))[1], None
    except FileNotFoundError:
        return None, "the vehicle declares no simulator contract"
    except ValueError as exc:  # YamlModelError
        return None, f"the simulator contract does not load: {exc}"


def _refused(kind: str, reason: str, message: str) -> dict[str, Any]:
    return {"refused": {"kind": kind, "reason": reason, "message": message}}


def _as_refused(exc: ValueError) -> dict[str, Any]:
    kind = refusal_kind(exc)
    assert kind is not None
    reason = str(getattr(exc, "reason", kind))
    message = getattr(exc, "message", None)
    if message is None:
        # SimDesignRefusalError keeps only "reason: message" as its text.
        text = str(exc)
        message = text[len(reason) + 2 :] if text.startswith(f"{reason}: ") else text
    return _refused(kind, reason, str(message))


def _job_image(params: Mapping[str, Any]) -> bytes:
    path = Path(str(params["image_path"]))
    try:
        image = path.read_bytes()
    except OSError as exc:
        raise EditSpecRefusalError("image_not_found", f"{path.name}: {exc}") from exc
    expected = str(params["sha256"])
    if sha256_hex(image) != expected:
        raise EditSpecRefusalError(
            "image_hash_mismatch", f"{path.name} is not image {expected}: the library changed"
        )
    return image


def run_job(
    kind: str,
    params: Mapping[str, Any],
    *,
    kit: SimKit | None = None,
    registry: TuneRevisionRegistry | None = None,
) -> dict[str, Any]:
    """The workbench child's entry (W09.2's job kind ``rom_sim``).

    ``params``: ``image_path`` (the library's plain image), ``sha256`` (its
    key, checked against the bytes), ``revision_match``, ``profile_dir``,
    and ``request`` (a :class:`SimRequest` as JSON) for ``rom_sim`` or
    ``label`` and ``edits`` for ``rom_preview``. A refusal comes back as
    ``{"refused": {"kind", "reason", "message"}}``: the refusal classes do
    not survive pickling, so raised from the child they would reach the
    route as an opaque failure. Anything else raises."""
    if kind not in JOB_KINDS:
        raise ValueError(f"rom_editor job kind {kind!r} is not one of {list(JOB_KINDS)}")
    try:
        image = _job_image(params)
        profile_dir = Path(str(params["profile_dir"]))
        revision_match = dict(params["revision_match"])
        if kind == "rom_preview":
            return preview_edits(
                image,
                revision_match,
                str(params["label"]),
                params["edits"],
                profile_dir,
                sha256=str(params["sha256"]),
                kit=kit,
            )
        try:
            request = SimRequest.model_validate(params["request"])
        except ValidationError as exc:
            return _refused("request", "request_invalid", str(exc))
        return simulate_edits(
            image,
            revision_match,
            request,
            profile_dir,
            sha256=str(params["sha256"]),
            kit=kit,
            registry=registry,
        )
    except _REFUSAL_TYPES as exc:
        return _as_refused(exc)


__all__ = [
    "BASE_NOT_RECORDED",
    "CALIBRATION_NOT_MAPPED",
    "JOB_KINDS",
    "LEARNED_HELD",
    "LEARNED_SOURCES",
    "LTFT_LIMIT",
    "MAX_DRAWS",
    "MAX_GRID_POINTS",
    "NEVER_TYPICAL_FIELDS",
    "PARENT_CHECKSUM_FAILED",
    "REFUSALS",
    "SIM_KIT_UNDECLARED",
    "SIM_OTHER_PROGRAM",
    "SIM_SLOT",
    "SLOT_SOURCE",
    "STFT_LIMIT",
    "TABLE_NOT_VERIFIED",
    "TOOL_VERSION",
    "TYPICAL_FIELDS",
    "TYPICAL_KINDS",
    "TYPICAL_VALUES_FILE",
    "ExportedImage",
    "LearnedOrigin",
    "LearnedValues",
    "SimRequest",
    "SimulatedCells",
    "cli_learned",
    "compare_images",
    "current_contract_sha256",
    "declared_slot",
    "editor_slot",
    "editor_spec",
    "with_sim_slot",
    "export_edits",
    "export_refusal",
    "file_candidate",
    "learned_state",
    "library_base",
    "preview_edits",
    "refusal_kind",
    "run_job",
    "scenario_template",
    "sim_base",
    "simulate_cells",
    "simulate_edits",
    "spec_candidate",
    "spec_export",
    "spec_yaml",
    "typical_values",
]
