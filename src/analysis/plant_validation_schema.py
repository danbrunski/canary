"""The intervention case and its frozen rules (E07.4, E09.12): the schema of a
profile's ``plant_interventions.yaml``, the flash boundary it names, and the
seal its verdicts carry.

What is here refuses at load or before anything is read:

* **The intervention case** (:class:`InterventionCase`). Base and candidate
  revisions and images are checked against ``tune_revisions.yaml``
  (:func:`resolve_boundary`); the flash boundary is read from it, never
  restated. The prediction of record is *preserved*: its document, the commit
  that first recorded it, that commit's time and the document's sha256 at that
  commit, and its bands copied with their table rows verbatim
  (:func:`verify_prediction_of_record` re-reads the commit). It is ordered
  against the flash by that commit time; nothing here re-dates it.
* **Frozen rules.** The scoring rules are hashed, with a time, before the first
  post-change recording is listed, and refuse to load if changed after. The
  ECU-output rules, their amendments and further predictions are frozen the
  same way, each on its own.

The tests that run a case are :mod:`src.analysis.plant_validation` (lambda and
trims, with the plant) and :mod:`src.analysis.plant_validation_ecu` (the ECU's
own outputs). This module imports neither.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Callable
from dataclasses import Field as DataclassField
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self, cast

from pydantic import Field, model_validator

from src.analysis.fuel_plant import FuelPlantRefusalError
from src.artifact_hash import sha256_json
from src.git_output import GitError, git_output
from src.paths import REPO_ROOT
from src.session import is_synthetic_session
from src.storage.sessions import session_started_at
from src.strict_model import StrictModel
from src.vehicle.tune_revisions import TuneRevision, TuneRevisionRegistry
from src.yaml_load import load_yaml

INTERVENTIONS_FILE = "plant_interventions.yaml"


_SEAL_KEY = secrets.token_bytes(32)


class Sealed:
    """A frozen dataclass sealed with an HMAC (a process-private key) over every
    other field, so one typed by a caller, or one edited with
    ``dataclasses.replace``, fails :meth:`verify`.

    A subclass is a frozen dataclass whose last field is ``seal: str``, made
    only through :meth:`_mint`. A subclass that sets ``KIND`` seals it into the
    body, so the same fields under another sealed class do not verify."""

    KIND: ClassVar[str | None] = None
    seal: str
    if TYPE_CHECKING:
        __dataclass_fields__: ClassVar[dict[str, DataclassField[Any]]]

    @classmethod
    def _digest(cls, fields: dict[str, Any]) -> str:
        if cls.KIND is not None:
            fields = {"kind": cls.KIND, **fields}
        body = json.dumps(fields, sort_keys=True, default=list).encode()
        return hmac.new(_SEAL_KEY, body, hashlib.sha256).hexdigest()

    @classmethod
    def _mint(cls, **fields: Any) -> Self:
        make = cast("Callable[..., Self]", cls)
        return make(**fields, seal=cls._digest(fields))

    def verify(self) -> bool:
        fields = {k: v for k, v in asdict(self).items() if k != "seal"}
        return hmac.compare_digest(self.seal, self._digest(fields))


# -- the intervention case -----------------------------------------------------------


class PredictedBand(StrictModel):
    """One row of a preserved prediction: its operating band and change, as written."""

    #: Raw load-input counts, ``[lo, hi)``.
    load_input: tuple[int, int]
    #: rpm ``[lo, hi]``; ``None`` is the row's "any".
    rpm: tuple[float, float] | None = None
    #: Predicted change in delivered fuel, percent, ``[lo, hi]`` (richer > 0).
    fuel_change_pct: tuple[float, float]
    #: The table row exactly as the document has it at the recording commit.
    as_written: str = Field(min_length=1)

    @model_validator(mode="after")
    def _ordered(self) -> PredictedBand:
        if not self.load_input[0] < self.load_input[1]:
            raise ValueError(f"load band {self.load_input} is empty")
        if self.fuel_change_pct[0] > self.fuel_change_pct[1]:
            raise ValueError(f"change range {self.fuel_change_pct} is reversed")
        return self


class LedgerStatus(StrictModel):
    status: Literal["recorded", "not_recorded"]
    record_id: str | None = None
    reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def _id(self) -> LedgerStatus:
        if (self.status == "recorded") != (self.record_id is not None):
            raise ValueError("a record id goes with, and only with, status recorded")
        return self


class PredictionOfRecord(StrictModel):
    """A prediction preserved as first recorded: never edited, never re-dated."""

    document: str = Field(min_length=1)
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    #: The commit's own time: the instant the prediction is ordered by.
    committed_at: datetime
    #: sha256 of the document's bytes at ``commit``.
    text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    bands: list[PredictedBand] = Field(min_length=1)
    ledger: LedgerStatus


class LearnedStatePolicy(StrictModel):
    """How the flash leaves a learned trim, and when that declaration stops holding."""

    quantity: str = Field(min_length=1)
    #: The contract event that resets it.
    reset_event: str = Field(min_length=1)
    #: Its value after the reset, percent.
    reset_value_pct: float
    #: A post-change read further than this from ``reset_value_pct`` is
    #: ``ltft_relearning``: the declared state no longer holds there.
    relearn_tolerance_pct: float = Field(gt=0)
    evidence: str = Field(min_length=1)


class Matching(StrictModel):
    """Which pre-change read stands for a post-change one (same conditions)."""

    rpm_rel: float = Field(gt=0)
    load_input_abs: float = Field(gt=0)
    baro_kpa_abs: float = Field(gt=0)
    iat_c_abs: float = Field(gt=0)
    evidence: str = Field(min_length=1)


class EffectAcceptance(StrictModel):
    """Predeclared: when a direction/magnitude test has enough to say anything,
    and what it must meet."""

    declared_on: date
    min_pairs: int = Field(ge=1)
    min_floor_pairs: int = Field(ge=1)
    direction_agreement: float = Field(gt=0, le=1)
    within_uncertainty: float = Field(gt=0, le=1)
    #: Quantile of |pre-vs-pre residual| taken as the condition-matched floor.
    floor_quantile: float = Field(gt=0, lt=1)
    evidence: str = Field(min_length=1)


class CaseSplit(StrictModel):
    declared_on: date
    #: Pre-change recordings scored with the frozen plant (never fitted on here).
    pre: list[str] = Field(default_factory=list)
    #: Post-change recordings, reserved: listed before they are scored, never
    #: identification for any plant.
    post: list[str] = Field(default_factory=list)
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _disjoint(self) -> CaseSplit:
        both = sorted(set(self.pre) & set(self.post))
        if both:
            raise ValueError(f"recordings on both sides of the intervention: {both}")
        return self


class FloorRule(StrictModel):
    """Which pre-vs-pre pairs make the condition-matched noise floor.

    A pair may come from two recordings, or from one recording when its reads
    are at least ``min_separation_s`` apart: far enough that the two are not
    the same transient seen twice. The separation is chosen from physics
    (lambda transport delay, fuel-film and trim time constants), never tuned
    on data."""

    declared_on: date
    min_separation_s: float = Field(gt=0)
    evidence: str = Field(min_length=1)


class FrozenRules(StrictModel):
    """The scoring rules as declared before the first post-change recording.

    ``sha256`` is :meth:`InterventionCase.rules_sha256` at ``frozen_at``. Once
    ``split.post`` lists a recording, the rules must still hash to it and every
    post-change recording must start after ``frozen_at``: a rule edited after a
    post-change drive exists cannot load (as ``spent_held_out`` does for the
    plant's held-out drives)."""

    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    frozen_at: datetime


_SHA256 = r"^[0-9a-f]{64}$"


class EcuOutputSpec(StrictModel):
    """One ECU-side output scored against the truck (E09.12): the decoded
    integer logic's value, which the plant does not touch."""

    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    #: The ``output`` name in the prediction's ``traces.parquet``.
    trace_output: str = Field(min_length=1)
    #: The channel the truck reports it on.
    observed: str = Field(min_length=1)
    #: The application-model output it is (``ecu_application_model.yaml``),
    #: whose dependency chain
    #: :func:`~src.analysis.plant_validation_ecu.trim_independence` walks.
    model_output: str = Field(min_length=1)


class PredictionArtifact(StrictModel):
    """A simulator prediction written before the drives it is scored on.

    ``files`` are the sha256 values recorded with the prediction (E08.7 item
    5), never recomputed here: :func:`~src.analysis.plant_validation_ecu.verify_prediction_artifact`
    refuses any difference (``prediction_artifact_changed``) before a post-change read is
    taken. ``design_files`` are the design's own files, hashed before any
    scoring, since the prediction recorded only the design's canonical hash."""

    #: Directory name under the predictions root (outside the checkout).
    artifact: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    recorded_in: str = Field(min_length=1)
    design_sha256: str = Field(pattern=_SHA256)
    result_digest: str = Field(pattern=_SHA256)
    result: str = Field(min_length=1)
    traces: str = Field(min_length=1)
    design: str = Field(min_length=1)
    design_record: str = Field(min_length=1)
    files: dict[str, str] = Field(min_length=1)
    design_files: dict[str, str] = Field(min_length=1)

    @model_validator(mode="after")
    def _named(self) -> PredictionArtifact:
        for label, digest in {**self.files, **self.design_files}.items():
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError(f"{label}: {digest!r} is not a sha256")
        for name in (self.result, self.traces):
            if name not in self.files:
                raise ValueError(f"{name} is scored but its recorded hash is not in files")
        for name in (self.design, self.design_record):
            if name not in self.design_files:
                raise ValueError(f"{name} is read but its hash is not in design_files")
        return self


class EcuOutputRules(StrictModel):
    """E09.12: effect tests on the ECU-side outputs, per matched pair, with the
    case's matching, floor and acceptance. The pre-change side is the
    prediction's own design points; the post-change side is each output's own
    reads on the recordings listed in ``post``. The plant is not used, so its
    qualification does not gate the verdict."""

    declared_on: date
    prediction: PredictionArtifact
    #: The predicted change at a point is the draws' quantiles of the relative
    #: change (inverted CDF, as the prediction's own cell table), ``[lo, hi]``,
    #: and their median as the central value.
    interval_quantiles: tuple[float, float]
    #: A test with no pair whose central prediction is signed has no direction
    #: to agree with: it is judged on within-uncertainty alone, named
    #: ``direction_not_applicable``.
    unsigned_prediction: Literal["within_only"]
    outputs: list[EcuOutputSpec] = Field(min_length=1)
    #: Post-change recordings, listed before they are scored. Every recording
    #: on the candidate revision must be here (``post_recording_undeclared``).
    post: list[str] = Field(default_factory=list)
    frozen_rules: FrozenRules
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _ordered(self) -> EcuOutputRules:
        lo, hi = self.interval_quantiles
        if not 0.0 < lo < 0.5 < hi < 1.0:
            raise ValueError(f"interval quantiles {self.interval_quantiles} must bracket 0.5")
        ids = [o.id for o in self.outputs]
        if len(set(ids)) != len(ids):
            raise ValueError(f"duplicate output ids {ids}")
        if len(set(self.post)) != len(self.post):
            raise ValueError("a post-change recording is listed twice")
        return self


#: What an ECU-output test compares per pair. ``raw``: the output's own value.
#: ``air_normalised``: BFS x rpm / MAF, which the decoded steady chain makes
#: proportional to K x FC / 128 (:class:`EcuAmendment`).
EcuQuantity = Literal["raw", "air_normalised"]


class EcuAmendment(StrictModel):
    """A versioned amendment to the ECU-output rules: never an edit of the
    block it amends, which stays frozen with its own verdict.

    ``amends`` is the frozen sha256 of the rules it replaces (the
    ``ecu_outputs`` block for version 2, the previous amendment after), and
    its own ``frozen_rules`` hash :meth:`rules_sha256`. ``reason`` states why
    and on what evidence it was made; it must say what post-change data
    existed then, so it cannot have been chosen to fit them."""

    version: int = Field(ge=2)
    declared_on: date
    amends: str = Field(pattern=_SHA256)
    #: Output id -> the quantity compared; an output not named keeps ``raw``.
    quantities: dict[str, EcuQuantity] = Field(min_length=1)
    #: BFS at or above this is the rpm ceiling's clamp (``0xD8B3 << 8``), not
    #: ``4 x 0xFFFF105C``: excluded as ``*_at_ceiling`` under ``air_normalised``.
    bfs_ceiling_counts: int = Field(gt=0, le=0xFFFF)
    #: ``predicted_beyond_floor`` (version 3): a pair counts toward the
    #: verdict only where the design point's predicted |change| exceeds the
    #: output's condition-matched floor, so the test has power there; fewer
    #: than ``acceptance.min_pairs`` such pairs is ``insufficient_evidence``
    #: named ``prediction_unresolvable``. ``None``: every predicted pair counts.
    resolvable: Literal["predicted_beyond_floor"] | None = None
    #: Version 3: reads whose regime is ``unknown`` are excluded by name
    #: (``*_regime_unknown``) rather than paired as a regime of their own.
    exclude_unknown_regime: bool | None = None
    reason: str = Field(min_length=1)
    frozen_rules: FrozenRules
    evidence: str = Field(min_length=1)

    def rules_sha256(self) -> str:
        """Over every rule field; an unset (``None``) field is left out, so a
        field added for a later version never moves an earlier one's hash."""
        rules = self.model_dump(
            mode="json", exclude={"frozen_rules", "evidence"}, exclude_none=True
        )
        # compact=False: frozen_rules.sha256 in plant_interventions.yaml was made so
        return sha256_json(rules, compact=False)


class PostAppend(StrictModel):
    """One post-change recording declared after the ECU-output rules froze.

    The post list is append-only and outside every frozen hash, as E07.4's
    ``split.post`` is outside its own: ``chain_sha256`` is
    :func:`post_chain_sha256` of the entry before (the ``ecu_outputs`` frozen
    sha for the first), so removing, reordering or editing an entry before the
    last refuses (``post_list_rewritten``). Dropping the last entry leaves the
    recording on disk undeclared, which
    :func:`~src.analysis.plant_validation_ecu.score_ecu_outputs` refuses
    (``post_recording_undeclared``)."""

    recording: str = Field(min_length=1)
    appended_on: date
    chain_sha256: str = Field(pattern=_SHA256)


def post_chain_sha256(previous: str, recording: str, appended_on: date) -> str:
    """The next link of the append-only post list: the link before, the
    recording and the day it was declared. The chain carries no key, so it
    catches an edit that does not recompute the links after it; against a
    recomputed rewrite the record is the disk scan
    (``post_recording_undeclared``) and git history."""
    return hashlib.sha256(f"{previous}:{recording}:{appended_on.isoformat()}".encode()).hexdigest()


class EcuPredictionBlock(StrictModel):
    """A further prediction of the same intervention scored on the ECU-side
    outputs (E09.12), frozen on its own: never an edit of ``ecu_outputs``,
    whose artifact stays frozen inside its own sha.

    It shares the case's flash, images, E07.4 matching, floor and acceptance,
    and its declared post-change recordings (``ecu_outputs.post`` plus
    ``ecu_post_appended``): those belong to the intervention, not to one
    prediction. It carries its own artifact and hashes, outputs and quantities,
    and the amendment-3 rules (``resolvable`` and ``exclude_unknown_regime``)
    as required fields rather than an amendment chain.

    ``design_recordings`` are the drives its design was built from, checked
    against the design's own record before scoring (``design_recordings_mismatch``).
    ``null_control`` are pre-flash drives on the base image scored against this
    prediction as if they were post-change: none may be a design recording
    (``null_control_in_design``), since a design point paired with its own
    drive is not an independent no-change comparison. ``co_observed_at_freeze``
    is, per output, how many co-observed post-change pairs existed when the
    block froze: the order evidence, stated as a number."""

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]*$")
    declared_on: date
    prediction: PredictionArtifact
    design_recordings: list[str] = Field(min_length=1)
    null_control: list[str] = Field(min_length=1)
    interval_quantiles: tuple[float, float]
    unsigned_prediction: Literal["within_only"]
    outputs: list[EcuOutputSpec] = Field(min_length=1)
    #: Output id -> the quantity compared; an output not named keeps ``raw``.
    quantities: dict[str, EcuQuantity] = Field(min_length=1)
    bfs_ceiling_counts: int = Field(gt=0, le=0xFFFF)
    resolvable: Literal["predicted_beyond_floor"]
    exclude_unknown_regime: Literal[True]
    co_observed_at_freeze: dict[str, int]
    reason: str = Field(min_length=1)
    frozen_rules: FrozenRules
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _ordered(self) -> EcuPredictionBlock:
        lo, hi = self.interval_quantiles
        if not 0.0 < lo < 0.5 < hi < 1.0:
            raise ValueError(f"interval quantiles {self.interval_quantiles} must bracket 0.5")
        ids = [o.id for o in self.outputs]
        if len(set(ids)) != len(ids):
            raise ValueError(f"duplicate output ids {ids}")
        unknown = sorted(set(self.quantities) - set(ids))
        if unknown:
            raise ValueError(f"block {self.id} names quantities for outputs {unknown} it lacks")
        if sorted(self.co_observed_at_freeze) != sorted(ids):
            raise ValueError(
                f"co_observed_at_freeze names {sorted(self.co_observed_at_freeze)}, the block's "
                f"outputs are {sorted(ids)}: state the order evidence for every output"
            )
        if any(n < 0 for n in self.co_observed_at_freeze.values()):
            raise ValueError("co_observed_at_freeze counts pairs: none is negative")
        shared = sorted(set(self.null_control) & set(self.design_recordings))
        if shared:
            raise ValueError(
                f"null_control_in_design: {shared} built block {self.id}'s design, so they "
                "cannot be its independent no-change control"
            )
        if len(set(self.null_control)) != len(self.null_control):
            raise ValueError("a null-control drive is listed twice")
        return self

    def rules_sha256(self) -> str:
        """Over every rule field: all but ``frozen_rules`` and ``evidence``."""
        rules = self.model_dump(mode="json", exclude={"frozen_rules", "evidence"})
        # compact=False: frozen_rules.sha256 in plant_interventions.yaml was made so
        return sha256_json(rules, compact=False)


class MafCurves(StrictModel):
    """sha256 of each ROM's MAF curve (``maf_transfer_curve``'s bytes). The curve
    turns the sensor reading into the airflow the ECM reports, so two ROMs with
    different curves report different numbers for the same air (E09.8)."""

    base: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate: str = Field(pattern=r"^[0-9a-f]{64}$")


class InterventionCase(StrictModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]*$")
    synthetic: bool = False
    base_revision: str
    candidate_revision: str
    base_image_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate_image_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    #: Outside the frozen rules' hash: a fact about the two images, not a rule.
    maf_curves: MafCurves
    #: The load input the prediction's bands are written in (a channel spec).
    load_input: str = Field(min_length=1)
    load_input_pair_tolerance_s: float = Field(gt=0)
    prediction_of_record: PredictionOfRecord
    learned_state: LearnedStatePolicy
    matching: Matching
    acceptance: EffectAcceptance
    floor: FloorRule
    split: CaseSplit
    #: Required once ``split.post`` is non-empty.
    frozen_rules: FrozenRules | None = None
    #: E09.12's tests on the plant-free outputs (BFS, target phi).
    ecu_outputs: EcuOutputRules | None = None
    #: Versioned amendments to ``ecu_outputs``, oldest first (E09.12).
    ecu_amendments: list[EcuAmendment] = Field(default_factory=list)
    #: Post-change recordings declared after ``ecu_outputs`` froze, append-only.
    ecu_post_appended: list[PostAppend] = Field(default_factory=list)
    #: Further predictions of this intervention scored on the ECU-side
    #: outputs, each frozen on its own (E09.12 follow-up).
    ecu_predictions: list[EcuPredictionBlock] = Field(default_factory=list)
    evidence: str = Field(min_length=1)

    def require_one_maf_curve(self, what: str) -> None:
        """Refuse (``maf_curves_differ``) a comparison that sets one ROM's reported
        airflow against the other's when their curves differ."""
        if self.maf_curves.base != self.maf_curves.candidate:
            raise FuelPlantRefusalError(
                "maf_curves_differ",
                f"{what} uses the airflow each ROM reports, and {self.base_revision} and "
                f"{self.candidate_revision} have different MAF curves: they report different "
                "airflow for the same air, so a right prediction would be scored as wrong",
            )

    def ecu_prediction(self, block_id: str) -> EcuPredictionBlock:
        found = next((b for b in self.ecu_predictions if b.id == block_id), None)
        if found is None:
            raise KeyError(f"case {self.id} has no ECU-output prediction block {block_id!r}")
        return found

    def ecu_post_recordings(self) -> list[str]:
        """Every declared post-change recording: the frozen block's, then the
        appended ones, in declaration order."""
        base = [] if self.ecu_outputs is None else list(self.ecu_outputs.post)
        return base + [a.recording for a in self.ecu_post_appended]

    def ecu_amendment(self, version: int) -> EcuAmendment:
        found = next((a for a in self.ecu_amendments if a.version == version), None)
        if found is None:
            raise KeyError(f"case {self.id} has no ECU-output amendment {version}")
        return found

    def ecu_rules_sha256(self) -> str:
        """sha256 over what decides an ECU-output score beyond E07.4's rules:
        the prediction and its recorded hashes, the interval, the outputs and
        their channels, and the post-change recordings. The matching,
        acceptance and floor it shares are frozen by :attr:`frozen_rules`,
        which :func:`~src.analysis.plant_validation_ecu.evaluate_ecu_outputs`
        requires (``rules_not_frozen``)."""
        if self.ecu_outputs is None:
            raise ValueError(f"case {self.id} declares no ecu_outputs")
        rules = self.ecu_outputs.model_dump(mode="json", exclude={"frozen_rules", "evidence"})
        # compact=False: frozen_rules.sha256 in plant_interventions.yaml was made so
        return sha256_json(rules, compact=False)

    def rules_sha256(self) -> str:
        """sha256 over everything that decides a score: the prediction's bands,
        the learned-state policy, matching, acceptance, the floor rule, the
        pre-change recordings and the load input with its pairing tolerance."""
        payload = {
            "pre": list(self.split.pre),
            "load_input": self.load_input,
            "load_input_pair_tolerance_s": self.load_input_pair_tolerance_s,
            "bands": [b.model_dump(mode="json") for b in self.prediction_of_record.bands],
            "learned_state": self.learned_state.model_dump(mode="json"),
            "matching": self.matching.model_dump(mode="json"),
            "acceptance": self.acceptance.model_dump(mode="json"),
            "floor": self.floor.model_dump(mode="json"),
        }
        # compact=False: frozen_rules.sha256 in plant_interventions.yaml was made so
        return sha256_json(payload, compact=False)

    @model_validator(mode="after")
    def _rules_frozen_before_post(self) -> InterventionCase:
        frozen = self.frozen_rules
        if frozen is not None and frozen.sha256 != self.rules_sha256():
            raise ValueError(
                f"rules_changed: case {self.id}'s scoring rules no longer hash to the frozen "
                f"{frozen.sha256[:12]}...; rules are fixed before any post-change drive is scored"
            )
        if self.split.post:
            if frozen is None:
                raise ValueError(
                    f"rules_not_frozen: case {self.id} lists post-change recordings without "
                    "frozen_rules"
                )
            at = (
                frozen.frozen_at
                if frozen.frozen_at.tzinfo
                else frozen.frozen_at.replace(tzinfo=UTC)
            )
            unknown = sorted(
                n
                for n in self.split.post
                if session_started_at(n) is None and not is_synthetic_session(n)
            )
            if unknown:
                raise ValueError(
                    f"recording_time_unknown: post-change {unknown} have no parseable start "
                    "time, so they cannot be shown to follow the frozen rules"
                )
            early = sorted(
                n
                for n in self.split.post
                if (started := session_started_at(n)) is not None and started <= at
            )
            if early:
                raise ValueError(
                    f"rules_frozen_after_post: {early} started before the rules were frozen "
                    f"({at.isoformat()})"
                )
        ecu = self.ecu_outputs
        if ecu is not None and ecu.frozen_rules.sha256 != self.ecu_rules_sha256():
            raise ValueError(
                f"rules_changed: case {self.id}'s ECU-output rules no longer hash to the frozen "
                f"{ecu.frozen_rules.sha256[:12]}...; they are fixed before any post-change read "
                "is scored"
            )
        self._check_amendments()
        self._check_post_appends()
        self._check_predictions()
        return self

    def _check_predictions(self) -> None:
        if not self.ecu_predictions:
            return
        if self.ecu_outputs is None:
            raise ValueError(
                f"case {self.id}: a prediction block shares ecu_outputs' post list and needs it"
            )
        ids = [b.id for b in self.ecu_predictions]
        if len(set(ids)) != len(ids) or "ecu_outputs" in ids:
            raise ValueError(f"prediction block ids {ids} must be unique and not 'ecu_outputs'")
        artifacts = [self.ecu_outputs.prediction.artifact] + [
            b.prediction.artifact for b in self.ecu_predictions
        ]
        if len(set(artifacts)) != len(artifacts):
            raise ValueError(
                f"prediction_artifact_duplicate: {artifacts} -- an artifact already scored "
                "under a frozen block is re-scored only by an amendment of that block"
            )
        for block in self.ecu_predictions:
            if block.frozen_rules.sha256 != block.rules_sha256():
                raise ValueError(
                    f"rules_changed: case {self.id}'s prediction block {block.id} no longer "
                    f"hashes to the frozen {block.frozen_rules.sha256[:12]}...; its rules are "
                    "fixed before any co-observed post-change pair is scored"
                )

    def _check_post_appends(self) -> None:
        if not self.ecu_post_appended:
            return
        if self.ecu_outputs is None:
            raise ValueError(f"case {self.id}: an appended post recording needs ecu_outputs")
        previous = self.ecu_outputs.frozen_rules.sha256
        seen = set(self.ecu_outputs.post)
        for k, entry in enumerate(self.ecu_post_appended):
            if entry.recording in seen:
                raise ValueError(f"post_recording_duplicate: {entry.recording} is already declared")
            seen.add(entry.recording)
            if session_started_at(entry.recording) is None and not is_synthetic_session(
                entry.recording
            ):
                raise ValueError(
                    f"recording_time_unknown: appended {entry.recording} has no parseable "
                    "start time"
                )
            expected = post_chain_sha256(previous, entry.recording, entry.appended_on)
            if entry.chain_sha256 != expected:
                raise ValueError(
                    f"post_list_rewritten: appended entry {k} ({entry.recording}) does not "
                    f"chain from the one before it ({previous[:12]}...): the post list is "
                    "append-only"
                )
            previous = entry.chain_sha256

    def _check_amendments(self) -> None:
        if not self.ecu_amendments:
            return
        if self.ecu_outputs is None:
            raise ValueError(f"case {self.id}: an ECU-output amendment needs ecu_outputs")
        previous = self.ecu_outputs.frozen_rules
        outputs = {o.id for o in self.ecu_outputs.outputs}
        for number, amendment in enumerate(self.ecu_amendments, start=2):
            if amendment.version != number:
                raise ValueError(
                    f"amendment versions run 2, 3, ...: found {amendment.version} at {number}"
                )
            if amendment.amends != previous.sha256:
                raise ValueError(
                    f"amendment_chain_broken: version {number} amends "
                    f"{amendment.amends[:12]}..., the rules before it are {previous.sha256[:12]}..."
                )
            if amendment.frozen_rules.sha256 != amendment.rules_sha256():
                raise ValueError(
                    f"rules_changed: case {self.id}'s ECU-output amendment {number} no longer "
                    f"hashes to the frozen {amendment.frozen_rules.sha256[:12]}..."
                )
            unknown = sorted(set(amendment.quantities) - outputs)
            if unknown:
                raise ValueError(f"amendment {number} names outputs {unknown} the case lacks")
            if amendment.frozen_rules.frozen_at < previous.frozen_at:
                raise ValueError(f"amendment {number} is frozen before the rules it amends")
            previous = amendment.frozen_rules


class InterventionFile(StrictModel):
    schema_version: Literal[1]
    cases: list[InterventionCase] = Field(min_length=1)

    def case(self, case_id: str) -> InterventionCase:
        found = next((c for c in self.cases if c.id == case_id), None)
        if found is None:
            raise KeyError(case_id)
        return found


def load_interventions(profile_dir: Path) -> InterventionFile:
    raw = load_yaml((profile_dir / INTERVENTIONS_FILE).read_text())
    return InterventionFile.model_validate(raw)


@dataclass(frozen=True)
class Boundary:
    """The flash, as the revision registry has it."""

    at: datetime
    precision: str | None
    base: TuneRevision
    candidate: TuneRevision


def resolve_boundary(case: InterventionCase, registry: TuneRevisionRegistry) -> Boundary:
    """The case's flash from ``tune_revisions.yaml``, refusing any disagreement.

    ``boundary_imprecise``: a flash time that is not ``exact`` cannot split
    samples or order a prediction against it."""
    by_name = {r.revision: r for r in registry.revisions}
    base, cand = by_name.get(case.base_revision), by_name.get(case.candidate_revision)
    if base is None or cand is None:
        raise FuelPlantRefusalError(
            "revision_unknown",
            f"{case.base_revision!r} / {case.candidate_revision!r} not both in the registry",
        )
    order = [r.revision for r in registry.revisions]
    if order.index(cand.revision) != order.index(base.revision) + 1:
        raise FuelPlantRefusalError(
            "not_consecutive",
            f"{cand.revision} does not directly follow {base.revision}: another flash between",
        )
    for label, rev, sha in (
        ("base", base, case.base_image_sha256),
        ("candidate", cand, case.candidate_image_sha256),
    ):
        if rev.image_sha256 != sha:
            raise FuelPlantRefusalError(
                "image_mismatch",
                f"{label} {rev.revision}: registry image {rev.image_sha256}, case {sha}",
            )
    if cand.flashed_at_precision != "exact":
        raise FuelPlantRefusalError(
            "boundary_imprecise",
            f"{cand.revision} flashed_at is {cand.flashed_at_precision!r}, not exact",
        )
    at = cand.flashed_at if cand.flashed_at.tzinfo else cand.flashed_at.replace(tzinfo=UTC)
    return Boundary(at, cand.flashed_at_precision, base, cand)


def prediction_order(case: InterventionCase, boundary: Boundary) -> str:
    """``prior`` when the prediction's recording commit precedes the flash."""
    when = case.prediction_of_record.committed_at
    when = when if when.tzinfo else when.replace(tzinfo=UTC)
    return "prior" if when < boundary.at else "post_hoc"


def verify_prediction_of_record(record: PredictionOfRecord, repo: Path = REPO_ROOT) -> list[str]:
    """Where the preserved record and its commit disagree; empty when they agree.

    Re-reads the document at the recording commit: its sha256, the commit's
    time, and every band's ``as_written`` row. Raises ``FuelPlantRefusalError``
    (``commit_unavailable``) when the commit is not in this clone."""
    try:
        text = git_output(
            "show", f"{record.commit}:{record.document}", repo=repo, check=True, text=False
        )
        stamp = git_output("show", "-s", "--format=%cI", record.commit, repo=repo, check=True)
    except GitError as exc:
        raise FuelPlantRefusalError(
            "commit_unavailable", f"{record.commit[:12]} is not readable here: {exc}"
        ) from exc
    problems: list[str] = []
    digest = hashlib.sha256(text).hexdigest()
    if digest != record.text_sha256:
        problems.append(f"document sha256 at the commit is {digest}, record {record.text_sha256}")
    committed = datetime.fromisoformat(stamp.strip())
    stated = (
        record.committed_at
        if record.committed_at.tzinfo
        else record.committed_at.replace(tzinfo=UTC)
    )
    if committed != stated:
        problems.append(f"commit time is {committed.isoformat()}, record {stated.isoformat()}")
    body = text.decode()
    for band in record.bands:
        if band.as_written not in body:
            problems.append(f"row not in the document as written: {band.as_written!r}")
    return problems


__all__ = [
    "INTERVENTIONS_FILE",
    "Boundary",
    "CaseSplit",
    "EcuAmendment",
    "EcuOutputRules",
    "EcuOutputSpec",
    "EcuPredictionBlock",
    "EcuQuantity",
    "EffectAcceptance",
    "FloorRule",
    "FrozenRules",
    "InterventionCase",
    "InterventionFile",
    "LearnedStatePolicy",
    "LedgerStatus",
    "Matching",
    "PostAppend",
    "PredictedBand",
    "PredictionArtifact",
    "PredictionOfRecord",
    "Sealed",
    "load_interventions",
    "post_chain_sha256",
    "prediction_order",
    "resolve_boundary",
    "verify_prediction_of_record",
]
