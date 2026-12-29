"""Mandatory authorization gate for ECU non-volatile writes.

There is deliberately no flash transport in this module.  It owns the token
that a transport must accept and the only block executor that may call one,
making the operator permission and live-state checks part of the write path
instead of a convention at its callers.

**A flash cannot be watched over OBD** (operator decision, 2026-12-29). The
ECM's own program is replaced by a RAM kernel before the first erase, so no
fresh OBD answer exists to check: a rule that demands one refuses every real
flash. The evidence is split instead, and neither half is relaxed silently:

* **Before entry**, while the ECM still answers, the full rule set runs
  (:meth:`NonvolatileWriteGuard.check_before_entry`): key on, engine off,
  stationary, battery, every reading fresh. The result is carried forward
  as :class:`PreEntryEvidence`, with its age in the audit log.
* **At authorization and before every later block**, the kernel must answer.
  An ECM running the kernel is not running the engine, which is stronger than
  any rpm reading. Battery voltage is checked live as before, and any road
  speed or engine speed heard since entry still refuses. Speed that nothing
  broadcasts is recorded as not rechecked, never as zero.
"""

from __future__ import annotations

import hashlib
import math
import numbers
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, TypeVar

from src.collection.hat_revision import fitted_hat
from src.config import HardwareConfig, NonvolatileWriteConfig
from src.control.audit import ControlAuditLogger
from src.timefmt import parse_iso_utc
from src.vehicle_state import VehicleState, engine_running_evidence

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_BlockContra = TypeVar("_BlockContra", contravariant=True)


class AuthorizationRefusedError(RuntimeError):
    """A non-volatile write did not satisfy a named interlock."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail

    def __reduce__(self) -> tuple[object, ...]:
        # Rebuilt from its constructor's arguments, so it survives a process
        # boundary (pickle); tests/test_exceptions_pickle.py holds every class to it.
        return (type(self), (self.code, self.detail), self.__dict__)


#: Where the vehicle's supply voltage is read from, in order of preference
#: (H03.2). The HAT's 12 V sense (``sensor:SUPPLY_VOLTAGE``, H03.1) reads with
#: the ECM asleep; ``obd:CONTROL_MODULE_VOLTAGE`` (Mode 01 PID 0x42) needs it
#: awake, which it is at the only state a write may start from
#: (``ignition_only``). The first *fresh* one wins; a stale preferred source
#: never hides a fresh fallback, and a stale fallback never passes.
SUPPLY_VOLTAGE_SOURCES: tuple[tuple[str, str], ...] = (
    ("sensor", "SUPPLY_VOLTAGE"),
    ("obd", "CONTROL_MODULE_VOLTAGE"),
)


#: The sources that keep reading while the ECM runs a flash kernel. PID 0x42 is
#: the ECM's own answer, so a write gated on it would lose it at the first erase.
VOLTAGE_SOURCES_DURING_A_WRITE = frozenset({"sensor:SUPPLY_VOLTAGE"})


@dataclass(frozen=True)
class SupplyVoltageSources:
    """The supply-voltage channels a write may be gated on, in preference
    order, and the ones held back with the reason. Build it with
    :func:`supply_voltage_sources`, which knows when no fitted HAT can supply
    the 12 V sense; :func:`supply_voltage_from_latest_rows` requires one, so
    no caller can skip that question."""

    order: tuple[tuple[str, str], ...]
    #: ``"<source>:<channel>: <why>"`` for each source held back.
    withheld: tuple[str, ...] = ()


def supply_voltage_sources(hardware: HardwareConfig) -> SupplyVoltageSources:
    """:data:`SUPPLY_VOLTAGE_SOURCES`, less a sense no HAT can supply.

    **An uncalibrated rev 2.1 sense is trusted for a write** (operator,
    2026-12-29). It was withheld until its ``gain_trim`` was measured against a
    meter, on the grounds that the divider's 1 % parts leave it about ±1.6 %
    out. That withholding made every write on the truck impossible rather than
    careful: the sense was held back, and the only source left -- the ECM's own
    reading -- is one :data:`VOLTAGE_SOURCES_DURING_A_WRITE` cannot accept,
    because it stops with the program the kernel replaces. So the gate refused
    on a rig that has in fact been reflashed many times.

    The margin absorbs the error. ±1.6 % at the 11.5 V floor is ±0.18 V, so a
    reading at the floor means at worst a true 11.3 V -- still about 0.8 V above
    the 10.48 V at which the ECM's own SecurityAccess handler refuses to unlock
    (``0xFFFF11A1 < 0x83``, 0.08 V per count). The uncertainty is a fifth of the
    margin the floor already carries over the hardware's own limit, and the
    alternative in practice is no voltage monitoring at all, which is what every
    UpRev flash on this truck has had.

    The reading stays marked ``calibrated: False`` in its own metadata, so what
    was measured and what was trimmed is still legible; measuring ``gain_trim``
    remains worth doing, it is simply not a precondition for writing.
    """
    sense = ("sensor", "SUPPLY_VOLTAGE")
    others = tuple(s for s in SUPPLY_VOLTAGE_SOURCES if s != sense)
    if not hardware.supply_voltage.enabled:
        return SupplyVoltageSources(SUPPLY_VOLTAGE_SOURCES)
    hat = fitted_hat(hardware.hat_revision)
    revision = hat.revision
    if revision is None:
        why = "; ".join(hat.problems) or "no CANary-HAT identified"
        return SupplyVoltageSources(others, (f"sensor:SUPPLY_VOLTAGE: {why}",))
    return SupplyVoltageSources(SUPPLY_VOLTAGE_SOURCES)


@dataclass(frozen=True)
class SupplyVoltageReading:
    """The supply voltage a write is gated on, and where it came from.

    ``volts`` is ``None`` when no source was fresh, and ``reason`` then says
    why for each source (absent, stale by how much, no numeric value) — the
    refusal quotes it. A bare ``float | None`` could only say "not reported",
    which does not tell the operator whether the 12 V sense is unplugged or
    the ECM stopped answering (H03.2). Build one with
    :func:`supply_voltage_from_latest_rows`, or :meth:`unknown`.
    """

    volts: float | None
    source: str | None
    age_seconds: float | None
    reason: str | None = None

    def __post_init__(self) -> None:
        """An unknown reading names why; a known one is a finite number from a
        named source with a finite, non-negative age. Anything else cannot be
        built, so no caller can hand the guard a half-formed reading (the
        guard re-checks regardless)."""
        if self.volts is None:
            if not self.reason:
                raise ValueError("an unknown supply voltage must carry its reason")
            return
        if isinstance(self.volts, bool) or not math.isfinite(self.volts):
            raise ValueError(f"supply voltage must be a finite number, not {self.volts!r}")
        if not self.source:
            raise ValueError("a supply voltage must name its source")
        age = self.age_seconds
        if age is None or isinstance(age, bool) or not math.isfinite(age) or age < 0:
            raise ValueError(f"a supply voltage needs a finite age >= 0 s, not {age!r}")

    @classmethod
    def unknown(cls, reason: str) -> SupplyVoltageReading:
        return cls(volts=None, source=None, age_seconds=None, reason=reason)

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "volts": self.volts,
            "source": self.source,
            "age_seconds": None if self.age_seconds is None else round(self.age_seconds, 3),
            "reason": self.reason,
        }


def _row_instant(raw: object) -> datetime | None:
    if isinstance(raw, str):
        try:
            return parse_iso_utc(raw)
        except ValueError:
            return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=UTC)
    return None


def supply_voltage_from_latest_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    now: datetime,
    max_age_seconds: float,
    sources: SupplyVoltageSources,
) -> SupplyVoltageReading:
    """The production supply-voltage reader for :class:`NonvolatileWriteSignals`.

    ``rows`` are latest-per-channel rows (``{source, channel, value,
    timestamp}``, what ``dashboard.readers.read_latest_per_channel`` returns
    for the session being written — pass the writer's live directory, or a
    capture is invisible). Tries ``sources`` in order (from
    :func:`supply_voltage_sources`) and returns the first whose newest value
    is a finite number stamped no more
    than ``max_age_seconds`` before ``now`` (and not after it: a reading from
    the future is a clock fault, not a fresh one). Anything else is an
    unknown reading naming why each source failed, which the guard refuses.
    Pure: the read stays with the caller.
    """
    wanted = set(sources.order)
    newest: dict[tuple[str, str], tuple[datetime | None, object]] = {}
    for row in rows:
        key = (str(row.get("source")), str(row.get("channel")))
        if key not in wanted:
            continue
        stamp = _row_instant(row.get("timestamp"))
        held = newest.get(key)
        if held is None or (stamp is not None and (held[0] is None or stamp > held[0])):
            newest[key] = (stamp, row.get("value"))
    why: list[str] = list(sources.withheld)
    for source, channel in sources.order:
        name = f"{source}:{channel}"
        entry = newest.get((source, channel))
        if entry is None:
            why.append(f"{name} has no reading in the latest rows")
            continue
        stamp, value = entry
        if isinstance(value, bool) or not isinstance(value, numbers.Real):
            why.append(f"{name} has no numeric value ({value!r})")
            continue
        volts = float(value)
        if not math.isfinite(volts):
            why.append(f"{name} is {volts!r}")
            continue
        if stamp is None:
            why.append(f"{name} has no readable timestamp")
            continue
        age = (now - stamp).total_seconds()
        if age < 0:
            why.append(f"{name} is stamped {-age:.1f} s in the future (clock fault)")
            continue
        if age > max_age_seconds:
            why.append(f"{name} is stale ({age:.1f} s old, limit {max_age_seconds:g} s)")
            continue
        return SupplyVoltageReading(volts=volts, source=name, age_seconds=age)
    return SupplyVoltageReading.unknown("no fresh supply voltage: " + "; ".join(why))


@dataclass(frozen=True)
class NonvolatileWriteSignals:
    """Fresh inputs sampled at an authorization/block boundary."""

    #: Carries the fresh-gated ``broadcast_rpm`` beside the verdict, which is
    #: what :func:`src.vehicle_state.engine_running_evidence` needs (R29.14).
    #: Build it with a ``derive_*`` function so that field is filled.
    vehicle_state: VehicleState
    vehicle_speed_kph: float | None
    vehicle_speed_freshness_seconds: float | None
    #: A reading, not a number: an unknown voltage carries its reason, and the
    #: guard re-checks the age itself (H03.2).
    battery_voltage: SupplyVoltageReading
    #: Recorded, never a rule (operator, 2026-12-29): the UPS backs up the Pi, and
    #: the supply a write depends on is the vehicle battery.
    ups_soc_percent: float | None

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "vehicle_state": self.vehicle_state.to_dict(),
            "vehicle_speed_kph": self.vehicle_speed_kph,
            "vehicle_speed_freshness_seconds": self.vehicle_speed_freshness_seconds,
            "battery_voltage": self.battery_voltage.to_audit_dict(),
            "ups_soc_percent": self.ups_soc_percent,
        }


SignalReader = Callable[[], NonvolatileWriteSignals]


@dataclass(frozen=True)
class PreEntryEvidence:
    """The last full look at the vehicle, while the ECM still answered OBD.

    Made only by :meth:`NonvolatileWriteGuard.check_before_entry`, which is
    what makes holding one mean that every rule passed at ``taken_monotonic``.
    """

    signals: NonvolatileWriteSignals
    taken_monotonic: float
    _guard: NonvolatileWriteGuard = field(repr=False, compare=False)
    #: The operator's own words, when *stationary* was attested rather than
    #: measured because the module could not answer OBD. ``None`` means every
    #: rule was measured, which is the only evidence an ordinary write accepts:
    #: :meth:`NonvolatileWriteGuard.authorize` refuses an attested one unless
    #: the request is a repair, so attesting cannot stand in for the engine-off
    #: check on a flash that could have made it.
    attested_by: str | None = None


@dataclass(frozen=True)
class KernelWindow:
    """A write made while the target module runs a RAM kernel."""

    evidence: PreEntryEvidence
    #: Asks the kernel now. ``False``, or raising, means it did not answer.
    kernel_answers: Callable[[], bool] = field(repr=False, compare=False)


@dataclass(frozen=True)
class NonvolatileWriteRequest:
    """One operator-present request naming the exact image and target ECU."""

    image_sha256: str
    ecu: str
    operator_confirmed_image_sha256: str
    operator_confirmed_ecu: str
    read_signals: SignalReader = field(repr=False, compare=False)
    #: Set when the module already runs a kernel. ``None`` keeps the full rule
    #: set, which such a module cannot pass.
    kernel_window: KernelWindow | None = None
    #: This write repairs a module an earlier write left unverified. The only
    #: request that may carry attested evidence, because it is the only one
    #: whose target may be unable to answer OBD at all -- and refusing it is
    #: not the safe default, since it leaves the module half-written.
    repair: bool = False


@dataclass(frozen=True)
class Authorization:
    """Opaque, short-lived, single-use permission for exactly one operation."""

    image_sha256: str
    ecu: str
    expires_monotonic: float
    _token: str = field(repr=False, compare=False)
    _guard: NonvolatileWriteGuard = field(repr=False, compare=False)


class AuthorizedBlockWriter(Protocol[_BlockContra]):
    """A future transport must require the authorization in its signature.

    ``position`` is where the block sits in this write's plan (0, 1, ...). It is
    **not** an address, and on a flash it is not the erase-sector number either
    -- the block itself carries that. The argument was called ``index`` until
    2026-12-28, when the flash job's wear ledger read it as the sector number
    and charged sector 15's erase to sector 0. Two integers that look alike, so
    neither is called ``index`` any more.
    """

    def __call__(
        self, authorization: Authorization, position: int, block: _BlockContra
    ) -> None: ...


class NonvolatileWriteGuard:
    """Mint and consume authorizations; re-check interlocks between blocks.

    Stricter than the ROM backup's engine check on purpose: a fresh broadcast
    engine speed must read exactly 0, not merely below the running threshold,
    so a cranking engine refuses (``broadcast_rpm_nonzero``) before it counts
    as running.
    """

    def __init__(
        self,
        *,
        policy: NonvolatileWriteConfig,
        audit: ControlAuditLogger,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.policy = policy
        self.audit = audit
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._readers: dict[str, SignalReader] = {}
        self._windows: dict[str, KernelWindow | None] = {}
        self._consumed: set[str] = set()

    def check_before_entry(self, read_signals: SignalReader) -> PreEntryEvidence:
        """Run every rule while the ECM still answers, and carry the result.

        Call it immediately before the kernel upload, with nothing in between:
        from the moment the kernel runs the engine cannot, and this covers the
        moments before.
        """
        signals = read_signals()
        taken = self._monotonic()
        payload: dict[str, Any] = {"signals": signals.to_audit_dict()}
        try:
            self._check_pre_entry(signals)
        except AuthorizationRefusedError as exc:
            payload.update({"reason_code": exc.code, "reason": exc.detail})
            self.audit.record(
                action="nonvolatile_write.pre_entry", result="refused", payload=payload
            )
            raise
        self.audit.record(action="nonvolatile_write.pre_entry", result="ok", payload=payload)
        return PreEntryEvidence(signals=signals, taken_monotonic=taken, _guard=self)

    def attest_before_entry(
        self, read_signals: SignalReader, *, stationary_attested_by: str
    ) -> PreEntryEvidence:
        """Evidence for a repair, whose target module may not answer OBD at all.

        A write that stopped part-way leaves the ECM in the RAM kernel or with
        an erased calibration, and either way it reports no rpm, no speed and
        no calibration id. :meth:`check_before_entry` therefore refuses every
        repair -- not because the vehicle is unsafe, but because the one module
        that would say so is the broken one. Refusing is not the safe default
        here: it leaves the module half-written, which is the state this
        operation exists to end (operator decision, 2026-12-29).

        So *stationary* is attested by the operator, in their own words, and
        everything else is still measured: the engine must not be running on
        any evidence available (:meth:`_check_no_engine` reads the broadcast,
        which does not depend on the module being flashed), any speed ever
        heard must be zero, and the battery must be above the floor from the
        HAT's own 12 V sense.

        **Attestation only counts when measurement is impossible.** If OBD is
        fresh the module is answering, so the full rule set runs and the
        attestation is ignored -- an unverified write can sit on an ECM that
        still runs its engine, for example one that wrote every block and only
        failed to read them back. The returned evidence is then a measured one,
        and carries no ``attested_by``.
        """
        signals = read_signals()
        taken = self._monotonic()
        state = signals.vehicle_state
        measurable = state.obd_freshness_seconds is not None and (
            state.obd_freshness_seconds <= self.policy.max_signal_age_seconds
        )
        payload: dict[str, Any] = {
            "signals": signals.to_audit_dict(),
            "stationary_attested_by": stationary_attested_by,
            "stationary_measured": measurable,
        }
        try:
            if measurable:
                self._check_pre_entry(signals)
            else:
                self._check_attested(signals, stationary_attested_by=stationary_attested_by)
        except AuthorizationRefusedError as exc:
            payload.update({"reason_code": exc.code, "reason": exc.detail})
            self.audit.record(
                action="nonvolatile_write.pre_entry_attested", result="refused", payload=payload
            )
            raise
        self.audit.record(
            action="nonvolatile_write.pre_entry_attested", result="ok", payload=payload
        )
        return PreEntryEvidence(
            signals=signals,
            taken_monotonic=taken,
            _guard=self,
            attested_by=None if measurable else stationary_attested_by,
        )

    def pre_entry_problem(self, read_signals: SignalReader) -> str | None:
        """What :meth:`check_before_entry` would refuse now, or ``None``.

        For a status page: it grants nothing and writes no audit record.
        """
        try:
            self._check_pre_entry(read_signals())
        except AuthorizationRefusedError as exc:
            return exc.detail
        return None

    def rehearse(self, request: NonvolatileWriteRequest) -> float:
        """Every check :meth:`authorize` makes, granting nothing.

        Returns the age in seconds of the evidence the request carries, which is
        what a slow entry and read put against ``max_pre_entry_age_seconds``.
        """
        _image, payload = self._checked(request, action="nonvolatile_write.rehearse")
        self.audit.record(action="nonvolatile_write.rehearse", result="ok", payload=payload)
        return float(payload["pre_entry"]["age_seconds"]) if "pre_entry" in payload else 0.0

    def authorize(self, request: NonvolatileWriteRequest) -> Authorization:
        image_sha256, payload = self._checked(request, action="nonvolatile_write.authorize")
        token = secrets.token_urlsafe(32)
        expires = self._monotonic() + self.policy.authorization_ttl_seconds
        with self._lock:
            self._readers[token] = request.read_signals
            self._windows[token] = request.kernel_window
        self.audit.record(
            action="nonvolatile_write.authorize",
            result="granted",
            payload={**payload, "ttl_seconds": self.policy.authorization_ttl_seconds},
        )
        return Authorization(
            image_sha256=image_sha256,
            ecu=request.ecu,
            expires_monotonic=expires,
            _token=token,
            _guard=self,
        )

    def _checked(
        self, request: NonvolatileWriteRequest, *, action: str
    ) -> tuple[str, dict[str, Any]]:
        """The image's hash and the audit payload, or a refusal audited as ``action``."""
        image_sha256 = request.image_sha256.strip().lower()
        payload: dict[str, Any] = {"image_sha256": image_sha256, "ecu": request.ecu}
        try:
            image_sha256 = check_operator_confirmation(
                image_sha256=request.image_sha256,
                confirmed_image_sha256=request.operator_confirmed_image_sha256,
                ecu=request.ecu,
                confirmed_ecu=request.operator_confirmed_ecu,
            )
            signals = request.read_signals()
            payload["signals"] = signals.to_audit_dict()
            window = request.kernel_window
            if window is None:
                self._check_signals(signals)
            else:
                payload["pre_entry"] = self._evidence_audit(window.evidence, signals)
                # Enforced here rather than at the call site: a caller holding
                # attested evidence must not be able to spend it on an ordinary
                # write by leaving ``repair`` unset, which would turn the
                # engine-off check into a sentence anyone can type.
                if window.evidence.attested_by is not None and not request.repair:
                    raise AuthorizationRefusedError(
                        "attested_evidence_for_a_normal_write",
                        "this evidence attests that the vehicle is stationary instead of "
                        "measuring it, which only a repair may rely on. An ordinary write "
                        "needs the module to answer OBD and show it",
                    )
                self._check_evidence(window.evidence)
                self._check_in_kernel(signals, window)
        except AuthorizationRefusedError as exc:
            payload.update({"reason_code": exc.code, "reason": exc.detail})
            self.audit.record(action=action, result="refused", payload=payload)
            raise
        return image_sha256, payload

    def begin(self, authorization: Authorization, *, image_sha256: str, ecu: str) -> None:
        """Consume once and check the state immediately before block zero."""
        token = self._validate_binding(authorization, image_sha256=image_sha256, ecu=ecu)
        with self._lock:
            if token in self._consumed:
                self._refuse_use(authorization, "already_used", "authorization is single-use")
            self._consumed.add(token)
        self._recheck(authorization, stage="before_first_block")

    def before_next_block(self, authorization: Authorization, *, block_index: int) -> None:
        """Abort before a later block if any live interlock changed."""
        if authorization._guard is not self or authorization._token not in self._consumed:
            self._refuse_use(
                authorization,
                "operation_not_started",
                "authorization has not started this operation",
            )
        self._recheck(authorization, stage=f"before_block_{block_index}")

    def complete(self, authorization: Authorization, *, block_count: int) -> None:
        self.audit.record(
            action="nonvolatile_write.complete",
            result="ok",
            payload={
                "image_sha256": authorization.image_sha256,
                "ecu": authorization.ecu,
                "block_count": block_count,
            },
        )

    def _validate_binding(
        self, authorization: Authorization, *, image_sha256: str, ecu: str
    ) -> str:
        if authorization._guard is not self:
            self._refuse_use(authorization, "wrong_guard", "authorization belongs to another guard")
        if self._monotonic() > authorization.expires_monotonic:
            self._refuse_use(authorization, "expired", "authorization has expired")
        if _normalise_sha256(image_sha256) != authorization.image_sha256:
            self._refuse_use(
                authorization, "image_mismatch", "authorization is bound to a different image"
            )
        if ecu != authorization.ecu:
            self._refuse_use(authorization, "ecu_mismatch", "authorization is bound to another ECU")
        return authorization._token

    def _recheck(self, authorization: Authorization, *, stage: str) -> None:
        reader = self._readers[authorization._token]
        signals = reader()
        window = self._windows[authorization._token]
        try:
            if window is None:
                self._check_signals(signals)
            else:
                # Not the evidence's age: that is judged once, before the first
                # erase. Running out of time between blocks would leave the ECU
                # half-written over a clock, with nothing wrong at the vehicle.
                self._check_in_kernel(signals, window)
        except AuthorizationRefusedError as exc:
            self.audit.record(
                action="nonvolatile_write.abort",
                result="refused",
                payload={
                    "image_sha256": authorization.image_sha256,
                    "ecu": authorization.ecu,
                    "stage": stage,
                    "reason_code": exc.code,
                    "reason": exc.detail,
                    "signals": signals.to_audit_dict(),
                    "pre_entry": (
                        None if window is None else self._evidence_audit(window.evidence, signals)
                    ),
                },
            )
            raise

    # -- the two halves of a flash's evidence --------------------------------

    def _evidence_audit(
        self, evidence: PreEntryEvidence, now: NonvolatileWriteSignals
    ) -> dict[str, Any]:
        """The carried evidence as the audit shows it: what, and how old."""
        return {
            "age_seconds": round(self._monotonic() - evidence.taken_monotonic, 1),
            "signals": evidence.signals.to_audit_dict(),
            "speed_rechecked": self._speed_since(evidence, now) is not None,
            # So a later reader of this record cannot mistake an attested
            # window for a measured one.
            "stationary_measured": evidence.attested_by is None,
            "stationary_attested_by": evidence.attested_by,
        }

    def _speed_since(
        self, evidence: PreEntryEvidence, signals: NonvolatileWriteSignals
    ) -> float | None:
        """Road speed observed after the evidence was taken, or ``None``.

        Anything heard since then counts, however long ago: the broadcast is
        recorded on change, so a vehicle that began to roll and held its speed
        is one reading, not a stream of them.
        """
        speed, age = signals.vehicle_speed_kph, signals.vehicle_speed_freshness_seconds
        if speed is None or age is None:
            return None
        return speed if age < self._monotonic() - evidence.taken_monotonic else None

    def _check_pre_entry(self, signals: NonvolatileWriteSignals) -> None:
        self._check_signals(signals)
        source = signals.battery_voltage.source
        if source not in VOLTAGE_SOURCES_DURING_A_WRITE:
            raise AuthorizationRefusedError(
                "battery_unreadable_during_write",
                f"battery voltage is only available from {source}, the ECM's own answer, which "
                "stops once the flash kernel runs. A flash needs the HAT's 12 V sense, enabled "
                "and calibrated",
            )

    def _check_attested(
        self, signals: NonvolatileWriteSignals, *, stationary_attested_by: str
    ) -> None:
        """Every rule a module that cannot answer OBD can still be held to.

        Deliberately not :meth:`_check_signals` minus the OBD rules: the engine
        and speed checks here read sources the broken module does not feed, so
        they are measurements and not concessions. What is *not* measured is
        exactly one thing -- that the vehicle is stationary -- and that is why
        it has to be said out loud.

        A speed heard at any time refuses if it is nonzero, with no age limit.
        A real failed flash began from a stationary vehicle, so a nonzero
        reading of any age says something is wrong; and after a daemon restart
        there is no reading at all, which must not block a genuine repair.
        """
        if not stationary_attested_by.strip():
            raise AuthorizationRefusedError(
                "stationary_not_attested",
                "the module being repaired cannot answer OBD, so nothing measures whether the "
                "vehicle is stationary. A repair needs the operator to state that it is, with "
                "the key on, in their own words",
            )
        self._check_no_engine(signals.vehicle_state)
        speed = signals.vehicle_speed_kph
        if speed is not None:
            # No freshness test on purpose; see the docstring.
            self._check_stationary(speed)
        self._check_supply(signals)
        source = signals.battery_voltage.source
        if source not in VOLTAGE_SOURCES_DURING_A_WRITE:
            raise AuthorizationRefusedError(
                "battery_unreadable_during_write",
                f"battery voltage is only available from {source}, the ECM's own answer, which "
                "a module in the flash kernel does not give. A repair needs the HAT's 12 V "
                "sense, enabled and calibrated",
            )

    def _check_evidence(self, evidence: PreEntryEvidence) -> None:
        if evidence._guard is not self:
            raise AuthorizationRefusedError(
                "pre_entry_foreign", "the pre-entry check was made by another guard"
            )
        age = self._monotonic() - evidence.taken_monotonic
        if not 0.0 <= age <= self.policy.max_pre_entry_age_seconds:
            raise AuthorizationRefusedError(
                "pre_entry_stale",
                f"the engine-off and stationary check is {age:.0f} s old, limit "
                f"{self.policy.max_pre_entry_age_seconds:.0f} s",
            )

    def _check_in_kernel(
        self,
        signals: NonvolatileWriteSignals,
        window: KernelWindow,
    ) -> None:
        """The rules that can still be asked once the kernel runs."""
        try:
            answers = window.kernel_answers()
        except Exception:  # noqa: BLE001 - any failure to ask is no answer
            answers = False
        if not answers:
            raise AuthorizationRefusedError(
                "kernel_silent",
                "the flash kernel did not answer, so nothing shows the ECM is not running the "
                "engine",
            )
        self._check_no_engine(signals.vehicle_state)
        speed = self._speed_since(window.evidence, signals)
        if speed is not None:
            self._check_stationary(speed)
        self._check_supply(signals)

    # -- the rules -----------------------------------------------------------

    @staticmethod
    def _check_no_engine(state: VehicleState) -> None:
        """Refuse on any evidence that the engine turns. Passing is not proof."""
        if state.state == "engine_running":
            raise AuthorizationRefusedError("engine_running", "engine is running")
        # The verdict alone is not enough (R29.14): the classifier prefers a
        # fresh OBD rpm, so the last OBD ``0`` keeps it at ``ignition_only``
        # for seconds after a start while the broadcast already reads 800.
        running = engine_running_evidence(state)
        if running is not None:
            raise AuthorizationRefusedError(
                "broadcast_engine_running", f"engine is running: {running}"
            )
        # ``rpm`` is the OBD reading while OBD is fresh, so it cannot show a
        # crank (1-399 rpm on the broadcast) behind a last OBD ``0``. A
        # fresh broadcast reads exactly 0 at key-on, engine-off: 2,484,155 of
        # 2,484,156 KOEO frames across 89 stored sessions, and the one
        # nonzero frame is an engine-stop edge (R29.14).
        if state.broadcast_rpm is not None and state.broadcast_rpm != 0:
            raise AuthorizationRefusedError(
                "broadcast_rpm_nonzero",
                f"broadcast engine speed is {state.broadcast_rpm:g} rpm, not zero",
            )

    def _check_stationary(self, speed_kph: float) -> None:
        # Negated so that NaN, which fails every comparison, refuses.
        if not abs(speed_kph) <= self.policy.stationary_speed_max_kph:
            raise AuthorizationRefusedError(
                "vehicle_moving", f"vehicle speed is {speed_kph:.2f} km/h"
            )

    def _check_signals(self, signals: NonvolatileWriteSignals) -> None:
        state = signals.vehicle_state
        if state.obd_freshness_seconds is None or (
            state.obd_freshness_seconds > self.policy.max_signal_age_seconds
        ):
            raise AuthorizationRefusedError(
                "engine_state_unknown",
                "cannot tell whether the engine is running from fresh OBD data",
            )
        if state.state in ("engine_running", "ignition_only"):
            self._check_no_engine(state)
        if state.state != "ignition_only":
            raise AuthorizationRefusedError(
                "engine_state_not_ignition_only",
                f"vehicle state is {state.state}; key-on/engine-off is required",
            )
        if state.rpm != 0:
            raise AuthorizationRefusedError("rpm_nonzero", f"engine RPM is {state.rpm!r}, not zero")
        if (
            signals.vehicle_speed_freshness_seconds is None
            or signals.vehicle_speed_freshness_seconds > self.policy.max_signal_age_seconds
        ):
            raise AuthorizationRefusedError(
                "speed_unknown",
                "cannot tell whether the vehicle is stationary from fresh speed data",
            )
        if signals.vehicle_speed_kph is None:
            raise AuthorizationRefusedError("speed_unknown", "vehicle speed is not reported")
        self._check_stationary(signals.vehicle_speed_kph)
        self._check_supply(signals)

    def _check_supply(self, signals: NonvolatileWriteSignals) -> None:
        battery = signals.battery_voltage
        if battery.volts is None or not math.isfinite(battery.volts):
            raise AuthorizationRefusedError(
                "battery_unknown",
                f"battery voltage unknown: {battery.reason or 'not reported'}",
            )
        # Re-checked here, not trusted from the reader: whatever built the
        # reading, a stale or undated voltage never passes.
        age = battery.age_seconds
        # ``not (0 <= age <= max)`` rather than two ``<``/``>`` tests: every
        # comparison with NaN is False, so the negated form refuses it.
        if (
            age is None
            or not math.isfinite(age)
            or not (0.0 <= age <= self.policy.max_signal_age_seconds)
        ):
            raise AuthorizationRefusedError(
                "battery_stale",
                f"battery voltage from {battery.source or 'an unnamed source'} is not fresh "
                f"(age {battery.age_seconds!r} s, limit "
                f"{self.policy.max_signal_age_seconds:g} s)",
            )
        if battery.volts < self.policy.min_battery_voltage:
            raise AuthorizationRefusedError(
                "battery_low",
                f"battery voltage {battery.volts:.2f} V ({battery.source}) is below "
                f"{self.policy.min_battery_voltage:.2f} V",
            )

    def _refuse_use(self, authorization: Authorization, code: str, detail: str) -> None:
        self.audit.record(
            action="nonvolatile_write.authorization_use",
            result="refused",
            payload={
                "image_sha256": authorization.image_sha256,
                "ecu": authorization.ecu,
                "reason_code": code,
                "reason": detail,
            },
        )
        raise AuthorizationRefusedError(code, detail)


def authorize_nonvolatile_write(
    request: NonvolatileWriteRequest,
    *,
    policy: NonvolatileWriteConfig,
    audit: ControlAuditLogger,
    monotonic: Callable[[], float] = time.monotonic,
) -> Authorization:
    """Authorize one exact image/ECU operation after all live checks pass."""
    return NonvolatileWriteGuard(policy=policy, audit=audit, monotonic=monotonic).authorize(request)


def execute_authorized_blocks[Block](
    authorization: Authorization,
    *,
    image_sha256: str,
    ecu: str,
    blocks: Iterable[Block],
    write_block: AuthorizedBlockWriter[Block],
) -> int:
    """Guarded skeleton for a future transport; performs no bus I/O itself."""
    guard = authorization._guard
    guard.begin(authorization, image_sha256=image_sha256, ecu=ecu)
    count = 0
    # ``position`` is the place in the plan, never an address and never a
    # flash sector number -- see AuthorizedBlockWriter.
    for position, block in enumerate(blocks):
        if position:
            guard.before_next_block(authorization, block_index=position)
        write_block(authorization, position, block)
        count += 1
    guard.complete(authorization, block_count=count)
    return count


def sha256_image(image: bytes) -> str:
    """Return the exact binding value shown in the operator confirmation."""
    return hashlib.sha256(image).hexdigest()


def check_operator_confirmation(
    *, image_sha256: str, confirmed_image_sha256: str, ecu: str, confirmed_ecu: str
) -> str:
    """The image's normalised hash, once the operator's words name it and this ECU.

    :meth:`NonvolatileWriteGuard.authorize` always asks. A caller with slow work
    to do first asks here as well, so a typing slip is not found after it.
    """
    image = _normalise_sha256(image_sha256)
    if _normalise_sha256(confirmed_image_sha256) != image:
        raise AuthorizationRefusedError(
            "permission_image_mismatch", "operator confirmation does not name this image hash"
        )
    if confirmed_ecu != ecu:
        raise AuthorizationRefusedError(
            "permission_ecu_mismatch", "operator confirmation does not name this ECU"
        )
    return image


def _normalise_sha256(value: str) -> str:
    normalised = value.strip().lower()
    if not _SHA256_RE.fullmatch(normalised):
        raise AuthorizationRefusedError("invalid_image_hash", "image SHA-256 must be 64 hex digits")
    return normalised


__all__ = [
    "Authorization",
    "AuthorizationRefusedError",
    "AuthorizedBlockWriter",
    "KernelWindow",
    "NonvolatileWriteGuard",
    "NonvolatileWriteRequest",
    "NonvolatileWriteSignals",
    "PreEntryEvidence",
    "SUPPLY_VOLTAGE_SOURCES",
    "SupplyVoltageSources",
    "SupplyVoltageReading",
    "VOLTAGE_SOURCES_DURING_A_WRITE",
    "authorize_nonvolatile_write",
    "check_operator_confirmation",
    "execute_authorized_blocks",
    "sha256_image",
    "supply_voltage_from_latest_rows",
    "supply_voltage_sources",
]
