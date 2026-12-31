"""Process-wide CAN transmit gate — "passive mode".

CANary's *broadcast* capture (``can_collector``) is listen-only by
construction, but the OBD side is not: ``can_obd_client`` and
``can_obd_collector`` transmit tester requests (Mode 01/03/06/07/09/0A polls,
Mode 22 DID reads, session control) and ISO-TP flow-control frames. That is
normally exactly what we want, and it is harmless — the ECU answers diagnostic
requests all day.

It stops being harmless when something *else* owns a diagnostic session with a
module: an ECU reprogramming tool holding a programming session, a bidirectional
actuator test, a scan tool mid-routine. Injecting unrelated requests into that
window can draw negative responses or perturb the other tool's sequencing.

Passive mode is the switch for those situations: the daemon keeps running —
broadcast CAN logging, storage, GPS, the anomaly pipeline, the dashboard — but
transmits nothing.

Two layers use this module:

* The OBD collector loop checks :func:`is_passive` and skips *issuing* requests
  altogether. That is the layer that matters for scheduler hygiene: if we only
  blocked the send, every request would time out, trip the miss-backoff logic,
  and passive mode would leave a degraded scheduler behind when it lifts.
* :class:`Question` is the backstop: every diagnostic ``bus.send()`` goes
  through an open one. It catches paths that don't go through the poll loop —
  ISO-TP flow control, ad-hoc client queries from control routes — including
  ones added later by someone who didn't know passive mode existed.

For a hardware-level guarantee that no software path can defeat, put the
controller itself in listen-only mode (``ip link set can0 type can
listen-only on``); the interface then cannot drive the bus at all, not even
ACK bits. That needs an interface down/up cycle, so it is a deliberate
procedure rather than a runtime toggle — this module is the runtime one.

Arming passive mode is easy to forget to undo — the operator's own retro
tonight ("I armed it twice and had to remember to disarm both times") is
exactly the failure mode ``ttl_seconds`` guards against: pass it to
``set_passive`` and the gate auto-disarms itself once the deadline passes,
even if nobody calls ``set_passive(False, ...)``. A background poll task
(``src.daemon.polling.poll_passive_ttl``) calls :func:`check_expiry`
periodically so a died session or a forgotten disarm doesn't silently log
nothing forever.

**ECM session ownership (H05.6).** The ECM has one diagnostic session, shared
between CAN and K-line: an active K-line stream starved CAN Mode 01 for ~132 s
on 2026-09-20. So besides the operator's passive switch, a *holder* may claim
the session — ``kline`` (CANary's own K-line collector) or ``foreign``
(another tester seen on K-line, e.g. UpRev or a scan tool) — and while any
claim stands, CAN diagnostic transmission is suppressed exactly as in passive
mode. :func:`is_passive` answers "is CAN diagnostic TX suppressed?", which is
what every existing caller means (the OBD loop, record arming and idle
shutdown all treat it as "OBD is stale by design"), so they need no change.
A foreign claim outranks our own; claims may carry a TTL, and
:func:`check_expiry` releases one whose TTL has passed. Broadcast CAN capture
is listen-only and never affected.

**Turns (R31).** The ECM answers one question at a time and holds one session, so
CANary's own modules take turns on the CAN side, and this module hands them out:

* A request and the wait for its answer are one :class:`Question`. Frames leave
  through it and in no other way, so the gate knows when one is in flight.
* :func:`take_turn` gives the link to one caller. It lets no new question start,
  waits for the one in flight to be answered or to time out, and returns a
  :class:`Turn`. Only questions asked with that turn are sent until it ends.
* :data:`HOLDERS` says how long each caller keeps the ECM. ``short`` turns (a few
  seconds) queue behind each other. A ``long`` one refuses new callers at once, with who
  has the ECM and since when. The K-line reader and another tester are on the wire
  whether or not it is their turn, so theirs stay claims (:func:`claim_ecm_session`)
  and can still cut a question off. :attr:`Question.interrupted` tells the asker.

**An armed passive survives a daemon restart (D03.30).** On 2026-09-24 the
operator had a scan tool connected with passive armed (TTL 1800 s); a deploy
restart came up with passive off and CANary sent Mode 01 for ~13 s before it
was re-armed by hand. The switch was process memory only. Now, once
:func:`restore_persisted` has named a state file (``src.main`` does it before
the startup VIN probe transmits; ``run_daemon`` does it before any collector
starts), every arm is written there — wall-clock ``armed_at``, ``ttl_seconds``
and ``source`` — and every disarm or TTL expiry removes it. The next process
restores an arm with TTL remaining before it transmits anything; one that
expired while the daemon was down is dropped, and the log says which. ECM
session *claims* are not persisted: they describe a live K-line exchange that
the next process re-detects, or a turn that ended with the process.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import TYPE_CHECKING, Any, Literal, Self

import can

from src.atomic_write import atomic_write_text
from src.collection import capture_generation, capture_lifetime

if TYPE_CHECKING:
    from src.config import CanaryConfig

log = logging.getLogger(__name__)

#: Environment variable consulted once at import so the daemon can be started
#: already-passive (``CANARY_PASSIVE=1 systemctl start canary``) without a
#: config edit or a race against the first poll.
PASSIVE_ENV_VAR = "CANARY_PASSIVE"

_TRUTHY = {"1", "true", "yes", "on"}

_lock = threading.Lock()
#: Notified when a caller waiting in :func:`take_turn` may have to look again.
_changed = threading.Condition(_lock)
_passive: bool = os.environ.get(PASSIVE_ENV_VAR, "").strip().lower() in _TRUTHY
_suppressed: int = 0
#: Set once at import purely so the status payload can explain *why* passive
#: mode is on when nobody remembers toggling it.
_source: str = "env" if _passive else "default"
#: ``time.monotonic()`` deadline for auto-disarm, or ``None`` for "stays
#: armed until manually disarmed" (the pre-TTL default behavior). Monotonic
#: rather than wall-clock so a system clock step (NTP sync, manual set)
#: can't extend or shorten an already-armed window.
_expires_at: float | None = None

#: Where an armed passive is persisted so it survives a restart (D03.30), or
#: ``None`` before :func:`restore_persisted` names one (a bare import, a CLI
#: tool, a unit test): then arming stays process memory only, as it always was.
_state_path: Path | None = None
#: Whether the state file on disk describes the current arm — set only by a
#: successful write (or a restore from a file that is still there), cleared
#: by a removal or a failed write. ``survives_restart`` reads this, never
#: merely "a path is configured": a swallowed write error must not let
#: ``restart_canary.sh`` promise the arm will be restored.
_persisted: bool = False
#: Schema version of the persisted state file.
PASSIVE_STATE_VERSION = 1
#: File name of the persisted state, beside the daemon's other control state.
PASSIVE_STATE_FILENAME = "passive_state.json"


def passive_state_path(config: CanaryConfig) -> Path:
    """Where the daemon persists an armed passive: the control-state
    directory (``trip_state``'s), beside the trip odometer.

    ``src.main`` asks with the *unscoped* config, before the VIN probe has
    picked a profile, because the probe itself transmits; so on a real start
    the file is not per-vehicle, which is right — passive describes the bus
    and whatever else is plugged into it, not the vehicle. It passes that
    path to ``run_daemon``; a caller that does not (tests, the validation
    harness) gets this function over its own config.
    """
    return config.daemon.trip_state.parent / PASSIVE_STATE_FILENAME


#: ``ecu_flash`` is a flash that is *running*: a restart or an update would cut
#: it off, so ``restart_canary.sh`` and the updater refuse while it stands.
#: ``ecu_repair`` is what a flash that failed part-way leaves behind. The ECM may
#: still be in the kernel, so nothing polls it, but nothing is running either, and
#: a restart harms nothing. One name for both would refuse every restart and
#: update until the repair succeeded, including the update that fixes the repair.
TurnHolder = Literal[
    "rom_backup",
    "memory_verify",
    "ram_tables",
    "format_read",
    "eeprom_read",
    "ecu_flash",
]
#: On the wire whether or not it is their turn: CANary's K-line reader and another tester.
WireHolder = Literal["kline", "foreign"]
EcmSessionHolder = WireHolder | TurnHolder | Literal["ecu_repair"]
EcmSessionOwner = Literal["can_diagnostics"] | EcmSessionHolder


@dataclass(frozen=True)
class HolderRule:
    """What a holder is called in a sentence, and what others do about it."""

    words: str
    #: ``short``: seconds, so others queue. ``long``: others are refused.
    #: ``wire``: a claim, not a turn. ``kept``: nothing runs, but the ECM is left alone.
    kind: Literal["short", "long", "wire", "kept"]


#: Every holder, the one that outranks the others first.
HOLDERS: Mapping[EcmSessionHolder, HolderRule] = MappingProxyType(
    {
        "foreign": HolderRule("another tester", "wire"),
        "kline": HolderRule("CANary's K-line reader", "wire"),
        "rom_backup": HolderRule("the ECU backup", "long"),
        "memory_verify": HolderRule("the RAM verifier", "short"),
        "ram_tables": HolderRule("a RAM table change", "short"),
        "format_read": HolderRule("a read of the ECU's format", "short"),
        "eeprom_read": HolderRule("an EEPROM read", "long"),
        "ecu_flash": HolderRule("an ECU flash", "long"),
        "ecu_repair": HolderRule("an ECU flash that still has to be repaired", "kept"),
    }
)

#: Why CANary is not asking the ECM anything on CAN.
QuietReason = Literal["passive_switch", "other_tester", "long_turn", "short_turn"]


@dataclass(eq=False)
class _Claim:
    #: ``time.monotonic()`` expiry, or ``None`` for "until released".
    until: float | None
    since: float
    since_wall: float
    why: str | None = None
    expected_seconds: float | None = None


@dataclass(eq=False)
class _Waiting:
    """A caller of :func:`take_turn` that has not been given the link yet."""

    holder: TurnHolder
    why: str
    since: float


_claims: dict[EcmSessionHolder, _Claim] = {}
#: The questions in flight, and the callers waiting for a turn, first come first.
_questions: list[Question] = []
_line: list[_Waiting] = []
#: Moves when a claim or the passive switch may have cut a question off.
_cuts: int = 0


@dataclass(frozen=True)
class ForeignTester:
    """The last frame another tester sent, as the K-line sniffer heard it (H06.4).

    ``foreign`` in ``ecm_session_owner`` says *that* someone else holds the
    session; this says *who* — the tester's own K-line address (``F1`` for a
    generic scan tool; UpRev uses its own) and the module it was talking to —
    and *when*, so an operator reading ``/status`` can tell a live UpRev
    session from one that went quiet a minute ago. Kept after the claim is
    released: "last heard 3 min ago" is the answer to "why did CAN pause?".
    """

    tester_address: int | None
    module_address: int | None
    heard_monotonic: float
    heard_wall: float

    def to_dict(self, now: float) -> dict[str, Any]:
        return {
            "tester_address": _hex_address(self.tester_address),
            "module_address": _hex_address(self.module_address),
            "last_heard_at": datetime.fromtimestamp(self.heard_wall, UTC).isoformat(),
            "seconds_since_heard": round(max(0.0, now - self.heard_monotonic), 1),
        }


def _hex_address(address: int | None) -> str | None:
    # The K-line module registry's spelling (``kline.sessions``): ``10``, ``F1``.
    return None if address is None else f"{address:02X}"


#: The most recent foreign tester frame, or ``None`` if none was heard since
#: start-up (or the last :func:`reset_ecm_session_claims`).
_foreign_tester: ForeignTester | None = None


def _owner_locked() -> EcmSessionOwner:
    return next((holder for holder in HOLDERS if holder in _claims), "can_diagnostics")


def _quiet_reason_locked() -> QuietReason | None:
    if _passive:
        return "passive_switch"
    if "foreign" in _claims:
        return "other_tester"
    # A caller in line already stops new questions: its turn has begun, in effect.
    holders = {*_claims, *(waiting.holder for waiting in _line)}
    if not holders:
        return None
    return "short_turn" if all(HOLDERS[h].kind == "short" for h in holders) else "long_turn"


def quiet_reason() -> QuietReason | None:
    """Why CAN diagnostic transmission is suppressed now, or ``None`` when it is not.

    ``short_turn`` is over in seconds. ``long_turn`` is a backup, a flash or CANary's
    own K-line reader."""
    with _lock:
        return _quiet_reason_locked()


def is_passive() -> bool:
    """True when CAN diagnostic transmission is currently suppressed: the
    operator's passive switch, or another holder owns the ECM session."""
    return quiet_reason() is not None


def passive_armed() -> bool:
    """The operator's passive switch alone, without session claims.

    :func:`is_passive` is also true while CANary's own K-line reader holds the
    ECM, so it cannot answer "may the K-line reader start?" — this can. Armed
    passive means *nothing* of CANary's transmits, on any bus: it is armed for
    another tool (a scan tool, a reflash), not for CAN alone.
    """
    with _lock:
        return _passive


def ecm_session_owner() -> EcmSessionOwner:
    """Who owns the ECM's diagnostic session right now."""
    with _lock:
        return _owner_locked()


def claim_held(holder: EcmSessionHolder) -> bool:
    """Whether ``holder`` has a claim standing, whoever outranks it.

    :func:`ecm_session_owner` reports only the highest-ranked holder, so it
    cannot answer "is the ROM backup reading?" while another claim also
    stands.
    """
    with _lock:
        return holder in _claims


def _owner_changed(previous: EcmSessionOwner, current: EcmSessionOwner, now: float) -> None:
    """Record it. Called with ``_lock`` held, so the capture ledger is told of the changes in
    the order they happened; neither module it tells calls back into this one."""
    if previous == current:
        return
    capture_generation.bump(f"ecm-session-{current}")
    if previous != "can_diagnostics":
        capture_lifetime.mark_paused(False, reason=f"ecm-session-{previous}", now=now)
    if current != "can_diagnostics":
        capture_lifetime.mark_paused(True, reason=f"ecm-session-{current}", now=now)
    log.warning(
        "ECM diagnostic session owner: %s -> %s",
        previous,
        current,
        extra={"ecm_session_owner": current, "previous_owner": previous},
    )


def claim_ecm_session(
    holder: EcmSessionHolder, *, ttl_seconds: float | None = None, now: float | None = None
) -> EcmSessionOwner:
    """Claim (or renew) the ECM session for whoever is on the K-line. Returns the owner
    before the claim. Renewing with a TTL pushes the expiry out.

    It stands at once, whatever is being asked, so it is only for a :data:`WireHolder`.
    CANary's own modules use :func:`take_turn`: ``tests/test_source_rules.py`` refuses a
    claim made anywhere but the K-line collector. Other holders are accepted because the
    flash job's tests claim as one, and those stay as they were (R31.5)."""
    return _claim(holder, ttl_seconds=ttl_seconds, now=now)


def _claim(
    holder: EcmSessionHolder, *, ttl_seconds: float | None = None, now: float | None = None
) -> EcmSessionOwner:
    global _cuts
    effective_now = time.monotonic() if now is None else now
    until = effective_now + ttl_seconds if ttl_seconds is not None else None
    with _changed:
        previous = _owner_locked()
        standing = _claims.get(holder)
        if standing is None:
            _claims[holder] = _Claim(until=until, since=effective_now, since_wall=time.time())
            _cuts += 1
        else:
            standing.until = until
        _changed.notify_all()
        _owner_changed(previous, _owner_locked(), effective_now)
    return previous


def release_ecm_session(holder: EcmSessionHolder, *, now: float | None = None) -> None:
    _release(holder, now=now)


def _release(
    holder: EcmSessionHolder, *, now: float | None = None, only: _Claim | None = None
) -> None:
    """``only`` leaves a later claim of the same holder alone."""
    with _changed:
        if only is None or _claims.get(holder) is only:
            _release_locked(holder, time.monotonic() if now is None else now)


def _release_locked(holder: EcmSessionHolder, now: float) -> None:
    previous = _owner_locked()
    _claims.pop(holder, None)
    _changed.notify_all()
    _owner_changed(previous, _owner_locked(), now)


def keep_for_repair() -> None:
    """Leave the ECM alone: a flash did not verify and its kernel may still be running.
    Not a turn, so it never waits and is never refused."""
    _claim("ecu_repair")


def end_repair() -> None:
    release_ecm_session("ecu_repair")


# -- turns -------------------------------------------------------------------

#: How long :func:`take_turn` waits for the link by default. A question takes at most a
#: second or two and a short turn a few; past this something is wrong, and saying so
#: is better than an answer nobody waits for.
TURN_WAIT_SECONDS = 10.0


class EcmBusyError(RuntimeError):
    """The link was not given. The message says who has it and since when."""


class TurnLapsedError(EcmBusyError):
    """The turn outlived its TTL and the ECM went back to polling."""


class Turn:
    """The CAN side of the ECM, held by one caller. From :func:`take_turn` only.

    Use it as a context manager, or call :meth:`release`. Hand it to
    :class:`~src.collection.can_obd_client.CanObdClient`, whose questions then go out."""

    def __init__(self, holder: TurnHolder, claim: _Claim, ttl_seconds: float | None) -> None:
        self.holder: TurnHolder = holder
        self._claim = claim
        self._ttl = ttl_seconds

    def _live_locked(self) -> bool:
        return _claims.get(self.holder) is self._claim

    def _may_send_locked(self) -> bool:
        return self._live_locked() and not _passive and len(_claims) == 1

    def problem(self) -> str | None:
        """Why nothing asked in this turn is sent any more, or ``None``."""
        with _lock:
            if self._may_send_locked():
                return None
            if _passive:
                return "passive mode was switched on, so nothing was sent"
            owner = _owner_locked()
        if owner == "can_diagnostics":
            return "the turn lapsed, so nothing was sent"
        return f"the ECM's session went to {owner}, so nothing was sent"

    def renew(self) -> None:
        """Push the expiry out. Raises :class:`TurnLapsedError` when it has passed: polling
        has resumed, so the turn is over and cannot be had back."""
        with _lock:
            if not self._live_locked():
                raise TurnLapsedError("the turn on the ECM lapsed and polling resumed")
            if self._ttl is not None:
                self._claim.until = time.monotonic() + self._ttl

    def release(self) -> None:
        """End the turn. Harmless twice, or after it lapsed."""
        _release(self.holder, only=self._claim)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()


def _since(claim: _Claim) -> str:
    return f"{datetime.fromtimestamp(claim.since_wall, UTC):%H:%M:%S} UTC"


def _held_by(holder: EcmSessionHolder, claim: _Claim) -> str:
    return f"the ECM is in use: held by {holder} ({HOLDERS[holder].words}) since {_since(claim)}"


def _about_to_take(ahead: _Waiting) -> str:
    return f"the ECM is in use: {HOLDERS[ahead.holder].words} ({ahead.holder}) is about to take it"


def _passive_words_locked() -> str:
    return f"passive mode is armed (source {_source}), so CANary sends nothing; switch it off first"


def _in_the_way_locked(holder: TurnHolder) -> list[EcmSessionHolder]:
    # The repair of a failed flash is itself a flash.
    beside = {"ecu_repair"} if holder == "ecu_flash" else set()
    return [h for h in HOLDERS if h in _claims and h not in beside]


def _refusal_locked(asking: _Waiting, *, queue: bool) -> str | None:
    """Why ``asking`` will not get the link however long it waits, or ``None``."""
    if _passive:
        return _passive_words_locked()
    for holder in _in_the_way_locked(asking.holder):
        if not queue or HOLDERS[holder].kind != "short":
            return _held_by(holder, _claims[holder])
    for ahead in _line[: _line.index(asking)]:
        if not queue or HOLDERS[ahead.holder].kind != "short":
            return _about_to_take(ahead)
    return None


def _still_waiting_locked(asking: _Waiting, now: float) -> str:
    waited = f"waited {now - asking.since:.1f} s for the ECM"
    holders = _in_the_way_locked(asking.holder)
    if holders:
        return f"{_held_by(holders[0], _claims[holders[0]])}; {waited}"
    if _questions:
        return f"the ECM is in use: a question is still in flight ({_questions[0].what}); {waited}"
    return f"the ECM is in use: others were first in line; {waited}"


def take_turn(
    holder: TurnHolder,
    *,
    why: str,
    expected_seconds: float,
    ttl_seconds: float | None,
    wait_seconds: float = TURN_WAIT_SECONDS,
    queue: bool = True,
) -> Turn:
    """The CAN side of the ECM, for ``holder`` alone, or :class:`EcmBusyError`.

    No question starts once this is called, and it returns when the one in flight has been
    answered or has timed out: never in the middle of one. It waits behind ``short`` turns
    for up to ``wait_seconds`` (``queue=False`` refuses instead) and refuses at once while
    anything longer has the ECM or passive mode is armed.

    ``why`` and ``expected_seconds`` are for whoever asks what the ECM is doing
    (``/status``). ``ttl_seconds`` ends the turn if the caller dies; a long one calls
    :meth:`Turn.renew`. ``None`` never expires. Blocks, so never on the event loop, and
    never inside a question of the same thread.
    """
    asking = _Waiting(holder, why, time.monotonic())
    until = asking.since + wait_seconds
    with _changed:
        _line.append(asking)
        try:
            while True:
                now = time.monotonic()
                refusal = _refusal_locked(asking, queue=queue)
                if refusal is not None:
                    raise EcmBusyError(refusal)
                if _line[0] is asking and not _in_the_way_locked(holder) and not _questions:
                    break
                if now >= until:
                    raise EcmBusyError(_still_waiting_locked(asking, now))
                _changed.wait(until - now)
            previous = _owner_locked()
            claim = _Claim(
                until=None if ttl_seconds is None else now + ttl_seconds,
                since=now,
                since_wall=time.time(),
                why=why,
                expected_seconds=expected_seconds,
            )
            _claims[holder] = claim
            _owner_changed(previous, _owner_locked(), now)
        finally:
            if asking in _line:
                _line.remove(asking)
            _changed.notify_all()
    return Turn(holder, claim, ttl_seconds)


def wait_for_polling(seconds: float) -> str | None:
    """Wait until ordinary questions go out again, for a caller that first needs what they
    bring in. It does not stand in line, because that itself stops them.

    ``None`` once they do. Otherwise who holds them back: at once when it is no short turn,
    and after ``seconds`` when it is."""
    until = time.monotonic() + seconds
    with _changed:
        while (quiet := _quiet_reason_locked()) is not None:
            left = until - time.monotonic()
            if quiet != "short_turn" or left <= 0:
                break
            _changed.wait(left)
        else:
            return None
        if _passive:
            return _passive_words_locked()
        owner = _owner_locked()
        if owner != "can_diagnostics":
            return _held_by(owner, _claims[owner])
        return _about_to_take(_line[0])


def not_short_holders() -> dict[EcmSessionHolder, str]:
    """Who has the ECM for longer than a caller would wait, and since when (``"20:14:03
    UTC"``). Empty when it is free or a short turn is about to end."""
    with _lock:
        return {
            holder: _since(_claims[holder])
            for holder, rule in HOLDERS.items()
            if holder in _claims and rule.kind != "short"
        }


# -- questions ---------------------------------------------------------------


class Question:
    """One request to a module and the wait for its answer, on one bus.

    The only way a diagnostic frame leaves CANary on CAN: :meth:`send` works while the
    question is open, flow control included. No turn starts while one is open, so keep it
    to one request. With ``turn`` it is asked in that turn; without, it is ordinary
    polling, which passive mode, a claim and any turn hold back.
    """

    def __init__(self, bus: can.BusABC, what: str, *, turn: Turn | None = None) -> None:
        self.what = what
        self._bus = bus
        self._turn = turn
        self._admitted = False
        self._cuts = 0

    def __enter__(self) -> Self:
        with _lock:
            self._cuts = _cuts
            self._admitted = (
                _quiet_reason_locked() is None
                if self._turn is None
                else self._turn._may_send_locked()
            )
            if self._admitted:
                _questions.append(self)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        with _changed:
            if self in _questions:
                _questions.remove(self)
            _changed.notify_all()

    @property
    def interrupted(self) -> bool:
        """It was not let out, or something took the ECM since. No answer then says
        nothing about the channel that was asked."""
        with _lock:
            return not self._admitted or self._cuts != _cuts

    def _may_send_locked(self) -> bool:
        if self not in _questions:
            return False
        if self._turn is not None:
            return self._turn._may_send_locked()
        # Not whoever is waiting in line: they wait for this question to end.
        return not _passive and not _claims

    def send(self, message: can.Message) -> bool:
        """Transmit one frame of it. True if it went out, False if it was suppressed.

        Callers must treat False as "no response is coming" — it is not an error, and it
        must not be counted as a bus fault or a request timeout. ``can.CanError`` is
        deliberately not caught here: existing call sites have their own logging and
        recovery for a genuinely failed send.
        """
        global _suppressed
        with _lock:
            if allowed := self._may_send_locked():
                suppressed = 0
            else:
                _suppressed += 1
                suppressed = _suppressed
        if not allowed:
            # Every suppressed frame at INFO would flood the log at poll rate;
            # the counter in the status payload is the real signal.
            log.debug(
                "passive mode suppressed CAN TX", extra={"what": self.what, "count": suppressed}
            )
            return False
        self._bus.send(message)
        return True


def note_foreign_tester(
    *,
    tester_address: int | None,
    module_address: int | None,
    now: float | None = None,
    now_wall: float | None = None,
) -> None:
    """Record that another tester was just heard (H06.4).

    Called by the K-line sniffer for every frame another tester sends, beside
    the claim it renews; ``None`` addresses mean "not known" (the capture
    attached mid-session, before any addressed frame). Shown in
    :func:`snapshot` as ``foreign_tester``.
    """
    global _foreign_tester
    heard = ForeignTester(
        tester_address=tester_address,
        module_address=module_address,
        heard_monotonic=time.monotonic() if now is None else now,
        heard_wall=time.time() if now_wall is None else now_wall,
    )
    with _lock:
        _foreign_tester = heard


def reset_ecm_session_claims(*, now: float | None = None) -> None:
    """Drop every claim and turn, and the last foreign tester heard (test and
    validation-harness setup)."""
    global _foreign_tester
    for holder in HOLDERS:
        release_ecm_session(holder, now=now)
    with _changed:
        _questions.clear()
        _line.clear()
        _foreign_tester = None
        _changed.notify_all()


def _persist_locked(enabled: bool, source: str, ttl_seconds: float | None) -> None:
    """Write (armed) or remove (disarmed) the state file. Caller holds ``_lock``.

    Never raises: a state file that cannot be written must not stop the
    operator arming passive — the arm itself holds in memory, and the error
    is logged so a restart that loses it is explained.
    """
    global _persisted
    path = _state_path
    if path is None:
        _persisted = False
        return
    try:
        if enabled:
            payload = {
                "version": PASSIVE_STATE_VERSION,
                "enabled": True,
                "armed_at": time.time(),
                "ttl_seconds": ttl_seconds,
                "source": source,
            }
            atomic_write_text(path, json.dumps(payload, sort_keys=True) + "\n", mkdir=True)
            _persisted = True
        else:
            _persisted = False
            path.unlink(missing_ok=True)
    except OSError:
        _persisted = False
        log.exception("could not persist passive state to %s; it will not survive a restart", path)


def set_passive(
    enabled: bool,
    *,
    source: str = "control",
    ttl_seconds: float | None = None,
    now: float | None = None,
    persist: bool = True,
) -> bool:
    """Enable/disable passive mode. Returns the *previous* state.

    ``source`` is recorded for the status payload so an operator can tell a
    deliberate toggle from an env-var boot. ``ttl_seconds`` (only meaningful
    when arming) schedules an auto-disarm after that many seconds —
    :func:`check_expiry` (polled by
    ``src.daemon.polling.poll_passive_ttl``) is what actually flips it back
    off; omit for the old "stays armed until manually disarmed" behavior.
    Disarming (``enabled=False``) always clears any pending TTL. ``now``
    overrides ``time.monotonic()`` (tests).

    Once a state file is configured (:func:`restore_persisted`), an arm is
    written to it and a disarm removes it, so the switch survives a daemon
    restart (D03.30). ``persist=False`` is for the restore itself, which must
    keep the original ``armed_at``/``source`` rather than restamp them.
    """
    global _passive, _source, _expires_at, _cuts
    effective_now = time.monotonic() if now is None else now
    with _changed:
        previous = _passive
        if enabled and not previous:
            _cuts += 1
        _changed.notify_all()
        _passive = bool(enabled)
        _source = source
        _expires_at = effective_now + ttl_seconds if enabled and ttl_seconds is not None else None
        if persist:
            _persist_locked(bool(enabled), source, ttl_seconds)
        if previous != bool(enabled):
            _passive_changed(bool(enabled), effective_now)
    if previous != bool(enabled):
        log.warning(
            "passive mode %s",
            "ENABLED (CAN TX suppressed)" if enabled else "disabled",
            extra={"passive": bool(enabled), "source": source, "ttl_seconds": ttl_seconds},
        )
    return previous


def _passive_changed(enabled: bool, now: float) -> None:
    """Polling stops or resumes: a new capture generation (C02.8), and a pause window in the
    capture-lifetime ledger (C03.4). Called with ``_lock`` held, as :func:`_owner_changed`."""
    capture_generation.bump("passive-on" if enabled else "passive-off")
    capture_lifetime.mark_paused(enabled, reason="passive", now=now)


def check_expiry(*, now: float | None = None) -> bool:
    """Auto-disarm if a TTL was set and it has passed. Returns whether it fired.

    Cheap and safe to call at whatever cadence
    ``src.daemon.polling.poll_passive_ttl`` chooses (seconds-scale is plenty
    — TTLs are minutes-scale) since it's a no-op unless both armed and
    expired.
    """
    global _passive, _expires_at
    effective_now = time.monotonic() if now is None else now
    # Found and ended under one lock: a turn renewed in between must not be ended.
    with _changed:
        expired = [
            holder
            for holder, claim in _claims.items()
            if claim.until is not None and effective_now >= claim.until
        ]
        for holder in expired:
            log.warning("ECM session claim by %s expired; released", holder)
            _release_locked(holder, effective_now)
        disarmed = _passive and _expires_at is not None and effective_now >= _expires_at
        if disarmed:
            _passive = False
            _expires_at = None
            _persist_locked(False, "ttl-expired", None)
            _passive_changed(False, effective_now)
            _changed.notify_all()
    if disarmed:
        log.warning("passive mode TTL expired; auto-disarmed", extra={"passive": False})
    return bool(expired) or disarmed


def state_path() -> Path | None:
    """The configured persistence file, or ``None`` (process memory only)."""
    with _lock:
        return _state_path


def configure_persistence(path: Path | None) -> None:
    """Name the state file without restoring from it (``None`` switches
    persistence off — test reset). :func:`restore_persisted` is what the
    daemon calls; this exists for the reset and for tests."""
    global _state_path, _persisted
    with _lock:
        _state_path = None if path is None else Path(path)
        _persisted = False


#: Source recorded when a state file exists but cannot be trusted (D03.30).
UNTRUSTED_STATE_SOURCE = "restored:untrusted-state"


def _arm_fail_safe(path: Path, cause: str) -> str:
    """A state file exists but cannot be trusted: arm passive with no TTL.

    Failing open here is the 2026-09-24 incident again — the daemon comes up
    transmitting beside a tool the operator armed passive for. The file is
    kept (a disarm through ``/control/passive`` removes it), so every restart
    until then fails safe the same way, and the log names the cause.
    """
    global _persisted
    set_passive(True, source=UNTRUSTED_STATE_SOURCE, persist=False)
    with _lock:
        # The file stays, and the next process arms from it again.
        _persisted = True
    log.error(
        "persisted passive state %s cannot be trusted (%s); passive ARMED with no TTL "
        "until disarmed through /control/passive",
        path,
        cause,
        extra={"passive": True, "source": UNTRUSTED_STATE_SOURCE, "cause": cause},
    )
    return "untrusted"


def restore_persisted(path: Path, *, now_wall: float | None = None) -> str:
    """Adopt ``path`` as the state file and restore an arm persisted there.

    Must run before anything transmits: ``src.main`` calls it before the
    startup VIN probe, ``run_daemon`` before any collector starts. Returns
    what happened, for the caller's log and the tests:

    * ``"absent"`` — no persisted arm; passive is whatever it already was;
    * ``"restored"`` — armed again with the TTL that was left (none if the
      arm had none), source ``restored:<original source>``;
    * ``"expired"`` — a readable file says the TTL ran out while the daemon
      was down; the file is removed and passive stays off;
    * ``"untrusted"`` — a file exists but cannot be read, is not JSON, has an
      unknown version or lacks ``armed_at``: **fails safe**, armed with no
      TTL (:data:`UNTRUSTED_STATE_SOURCE`), the file kept, an ERROR logged.
      Nothing says the other tool has left the bus.

    Wall clock, because monotonic time does not survive a process. A clock
    that stepped *backwards* across the restart cannot lengthen the arm past
    its original TTL (the remainder is clamped to it); one that stepped
    forwards shortens it, which is the one direction this cannot detect.
    Idempotent: ``src.main`` and ``run_daemon`` both call it with the same
    path in production, and the second call re-arms to the same deadline.
    """
    global _persisted
    configure_persistence(path)
    wall = time.time() if now_wall is None else now_wall
    try:
        text = Path(path).read_text()
    except FileNotFoundError:
        return "absent"
    except OSError as exc:
        return _arm_fail_safe(path, f"unreadable: {type(exc).__name__}: {exc}")
    try:
        payload = json.loads(text)
    except ValueError as exc:
        return _arm_fail_safe(path, f"not JSON: {exc}")
    if not isinstance(payload, dict) or payload.get("version") != PASSIVE_STATE_VERSION:
        version = payload.get("version") if isinstance(payload, dict) else None
        return _arm_fail_safe(path, f"unknown state version {version!r}")
    try:
        armed_at = float(payload["armed_at"])
        raw_ttl = payload.get("ttl_seconds")
        ttl = None if raw_ttl is None else float(raw_ttl)
    except (ValueError, KeyError, TypeError) as exc:
        return _arm_fail_safe(path, f"missing or malformed armed_at/ttl_seconds: {exc!r}")
    source = str(payload.get("source") or "unknown")
    restored_source = source if source.startswith("restored:") else f"restored:{source}"
    with _lock:
        armed_by_env = _passive and _source == "env"
    if armed_by_env:
        # ``CANARY_PASSIVE=1`` armed this process with no TTL; a persisted
        # TTL must not shorten that. The file stays for the next start.
        log.info("passive already armed by %s; persisted arm by %s not applied", "env", source)
        return "restored"
    if ttl is None:
        set_passive(True, source=restored_source, persist=False)
        with _lock:
            _persisted = True
        log.warning(
            "passive mode RESTORED after restart (armed by %s with no TTL; stays armed until "
            "disarmed)",
            source,
            extra={"passive": True, "source": restored_source, "ttl_seconds": None},
        )
        return "restored"
    remaining = min(ttl, armed_at + ttl - wall)
    if remaining <= 0:
        with _lock:
            _persist_locked(False, "expired-at-boot", None)
        log.warning(
            "persisted passive arm by %s expired %.0f s before this start; passive stays off",
            source,
            -remaining,
            extra={"passive": False, "source": source, "expired_seconds_ago": round(-remaining, 1)},
        )
        return "expired"
    set_passive(True, source=restored_source, ttl_seconds=remaining, persist=False)
    with _lock:
        _persisted = True
    log.warning(
        "passive mode RESTORED after restart (armed by %s, %.0f s of its %.0f s TTL left)",
        source,
        remaining,
        ttl,
        extra={"passive": True, "source": restored_source, "ttl_seconds": round(remaining, 1)},
    )
    return "restored"


def suppressed_count() -> int:
    """Number of frames dropped by the gate since process start."""
    with _lock:
        return _suppressed


def reset_suppressed() -> None:
    """Zero the suppression counter (tests)."""
    global _suppressed
    with _lock:
        _suppressed = 0


def _turn_status_locked(now: float) -> dict[str, Any] | None:
    holder = next((h for h in HOLDERS if h in _claims), None)
    if holder is None:
        return None
    claim = _claims[holder]
    return {
        "holder": holder,
        "kind": HOLDERS[holder].kind,
        "why": claim.why or HOLDERS[holder].words,
        "since": datetime.fromtimestamp(claim.since_wall, UTC).isoformat(),
        "held_seconds": round(max(0.0, now - claim.since), 1),
        "expected_seconds": claim.expected_seconds,
    }


def snapshot(*, now: float | None = None) -> dict[str, Any]:
    """Status-payload view of the gate."""
    effective_now = time.monotonic() if now is None else now
    with _lock:
        ttl_remaining = (
            round(max(0.0, _expires_at - effective_now), 1)
            if _passive and _expires_at is not None
            else None
        )
        return {
            "enabled": _passive,
            "source": _source,
            "suppressed_frames": _suppressed,
            "ttl_remaining_seconds": ttl_remaining,
            "ecm_session_owner": _owner_locked(),
            "ecm_session_claims": {
                holder: (
                    round(max(0.0, claim.until - effective_now), 1)
                    if claim.until is not None
                    else None
                )
                for holder, claim in sorted(_claims.items())
            },
            "tx_suppressed": _quiet_reason_locked() is not None,
            "quiet_reason": _quiet_reason_locked(),
            # R31.3: the owner's turn, or claim; ``None`` while CANary polls.
            "turn": _turn_status_locked(effective_now),
            "turns_waiting": [
                {
                    "holder": waiting.holder,
                    "why": waiting.why,
                    "waiting_seconds": round(max(0.0, effective_now - waiting.since), 1),
                }
                for waiting in _line
            ],
            # H06.4: who the foreign owner is and when it last spoke; kept
            # after its claim expires. ``None``: no other tester heard.
            "foreign_tester": (
                None if _foreign_tester is None else _foreign_tester.to_dict(effective_now)
            ),
            # D03.30: whether an arm is written where the next process will
            # restore it. False while armed means a restart drops it.
            "survives_restart": _passive and _persisted,
        }


__all__ = [
    "HOLDERS",
    "PASSIVE_ENV_VAR",
    "PASSIVE_STATE_FILENAME",
    "PASSIVE_STATE_VERSION",
    "TURN_WAIT_SECONDS",
    "UNTRUSTED_STATE_SOURCE",
    "EcmBusyError",
    "EcmSessionHolder",
    "EcmSessionOwner",
    "ForeignTester",
    "HolderRule",
    "Question",
    "QuietReason",
    "Turn",
    "TurnHolder",
    "TurnLapsedError",
    "WireHolder",
    "check_expiry",
    "claim_ecm_session",
    "claim_held",
    "configure_persistence",
    "ecm_session_owner",
    "end_repair",
    "is_passive",
    "keep_for_repair",
    "note_foreign_tester",
    "passive_armed",
    "passive_state_path",
    "quiet_reason",
    "not_short_holders",
    "release_ecm_session",
    "reset_ecm_session_claims",
    "reset_suppressed",
    "restore_persisted",
    "set_passive",
    "snapshot",
    "state_path",
    "suppressed_count",
    "take_turn",
    "wait_for_polling",
]
