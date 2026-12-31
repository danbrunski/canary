"""One vehicle-state classifier (R03.1).

``VehicleState`` used to be derived three times: ``dashboard.status`` from the
newest session's Parquet, ``dashboard.status`` again from the live feature
source, and ``daemon.inference`` for the scoring gate. The inference copy's
docstring said it mirrored the others, but it had lost the broadcast-RPM
fallback: during an all-DID capture (Mode 01 dark by the ECU's design)
``/status`` said ``engine_running`` while the inference gate said
``engine_off``. The two status copies disagreed with each other too: the live
one required CAN freshness before trusting the broadcast rpm and the Parquet
one did not.

The fallback now lives in :func:`classify_vehicle_state`'s signature. Every
caller hands over the OBD rpm *and* the broadcast rpm (``broadcast_rpm`` is a
required keyword), and the classifier decides which to use, so no caller can
skip it. The derivations below only gather inputs.

A leaf module: it imports nothing from ``dashboard``, ``daemon`` or
``control``, so the inference gate and the non-volatile-write gate can use it
without pulling in the status payload assembly.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from src.collection import tx_gate

# The CANary-HAT's 12 V sense (``hardware.supply_voltage``): the vehicle's
# battery as the OBD port delivers it, readable with every module asleep.
from src.collection.supply_voltage_collector import CHANNEL as SUPPLY_VOLTAGE_CHANNEL
from src.collection.vehicle_power import classify_supply
from src.decode.engineering import physical_value
from src.operating import ENGINE_RUNNING_MIN_RPM
from src.timefmt import parse_iso_utc

VehicleStateName = Literal[
    "engine_running",
    "ignition_only",
    "engine_off",
    "parked",
    "bench",
    "no_data",
    "replay",
    "passive",
    "unknown",
]

#: A channel that's been quiet longer than this is treated as "not flowing"
#: for the vehicle-state classification. OBD polls at ~1 Hz so 10 s is well
#: past the slowest realistic refresh.
FRESHNESS_THRESHOLD_SECONDS = 10.0

#: The ECM has stopped when the frame it sends its engine speed in, every 10 ms on
#: the Xterra, has been silent this long. OBD answers are polled, so their age cannot
#: say so before :data:`FRESHNESS_THRESHOLD_SECONDS`.
ECM_SILENT_SECONDS = 2.0
#: An OBD answer this much newer than that frame shows the ECM alive without it.
ECM_ANSWERED_SINCE_SECONDS = 1.0

#: Below this RPM (with OBD fresh) we call it "ignition_only / KOEO" rather
#: than "engine running"; the one definition is ``src.operating`` (R01.7).
RPM_RUNNING_THRESHOLD = ENGINE_RUNNING_MIN_RPM

#: Both buses silent: nothing is being recorded, whatever the reason.
#: ``parked`` (asleep on a live battery) and ``bench`` (no vehicle on the port)
#: are the cases the 12 V sense explains, ``no_data`` the case it does not.
QUIET_STATES: frozenset[str] = frozenset({"parked", "bench", "no_data"})

# Named groups of verdicts (R29.14). Each one used to be restated as a string
# set in the module that needed it, which is how ``parked`` (2026-10-04) took
# several edits to land. A consumer imports the group whose *meaning* it wants;
# ``tests/test_vehicle_state.py`` pins the membership and refuses a new string
# set of state names elsewhere in ``src/``.

#: The engine is running: what an autostarted capture waits for
#: (``capture_autostart``). ``ignition_only`` is deliberately absent — KOEO
#: reaches no set point and produces no pulls. Not the same question as "may
#: anything that needs the engine stopped proceed": for that use
#: :func:`engine_running_evidence`, which also reads a fresh broadcast rpm.
ENGINE_ON_STATES: frozenset[str] = frozenset({"engine_running"})

#: The key is on and the ECM is answering: KOEO or the engine running. Proof
#: the rig is attached to a live vehicle (``idle_shutdown``'s arming states)
#: and the "on" half of a key cycle (``key_cycle_pairing``).
KEY_ON_STATES: frozenset[str] = frozenset({"ignition_only", "engine_running"})

#: Verdicts that are no evidence about the key or the engine: the data is
#: re-emitted (``replay``), CANary is not asking (``passive``), or the rule
#: table could not decide (``unknown``). ``key_cycle_pairing`` ignores them.
UNTRUSTED_STATES: frozenset[str] = frozenset({"replay", "passive", "unknown"})

#: The ECM is not answering: key off with the bus awake (``engine_off``), or
#: both buses silent (:data:`QUIET_STATES`). ``tuning_readiness`` reports each
#: of these as not ready.
ECM_SILENT_STATES: frozenset[str] = frozenset({"engine_off"}) | QUIET_STATES

#: Parked or disconnected from a vehicle that is still there: what idle
#: shutdown counts down in (``idle_shutdown``, ``IdleShutdownConfig``). Not
#: ``bench`` — idle shutdown saves a parked vehicle's battery, and a bench Pi
#: draws from USB-C or the UPS — and not ``ignition_only`` (an operator at the
#: wheel running diagnostics) or ``unknown`` (if the classifier could not
#: decide, neither should a shutdown).
IDLE_STATES: frozenset[str] = ECM_SILENT_STATES - {"bench"}

#: The states IF and the sequence detector score in (``daemon.inference``).
#: ``replay`` re-emits real running-vehicle data through the live pipeline,
#: so it scores like ``engine_running``; no KOEO-trained model exists to make
#: ``ignition_only`` meaningful.
SCORABLE_STATES: frozenset[str] = frozenset({"engine_running", "replay"})

#: The decoded broadcast channel carrying engine speed. Stored as raw counts
#: (``decoded:`` rows are raw by design); scaled through the binding.
BROADCAST_RPM_CHANNEL = "ECM_RPM"


@dataclass(frozen=True)
class VehicleState:
    """Derived operational state — what's the truck doing right now?

    Surfaced in ``GET /status.vehicle_state`` so dashboards / agents stop
    guessing whether "no anomalies" means the detectors are broken vs. the
    engine just isn't running. The class is also documented in
    ``AGENTS.md`` because the live-vs-engine-off-vs-replay confusion has
    been a recurring source of wrong conclusions.
    """

    state: VehicleStateName
    rpm: float | None = None
    #: The decoded broadcast engine speed, in rpm, **only while CAN is fresh**
    #: (the same rule the classifier applies before falling back to it);
    #: ``None`` when absent or stale. Carried separately from ``rpm`` because
    #: the classifier prefers a fresh OBD rpm: a last OBD ``0`` stays fresh for
    #: up to ten seconds after a start, while this already reads 800. Read it
    #: through :func:`engine_running_evidence`, never by itself (R29.14).
    broadcast_rpm: float | None = None
    coolant_temp: float | None = None
    run_time: float | None = None
    obd_freshness_seconds: float | None = None
    can_freshness_seconds: float | None = None
    #: The HAT's 12 V sense, while fresh; ``None`` when absent or stale.
    supply_voltage: float | None = None
    replay_id: str | None = None
    #: CANary's own diagnostic transmission is suppressed (the operator's
    #: passive switch, or another tester holds the ECM session). OBD
    #: staleness then means "not asking", not "not answering" (D03.30).
    passive: bool = False
    #: Why it is suppressed (``tx_gate.quiet_reason``, R31.3): ``short_turn`` is CANary's
    #: own work, over in seconds; ``long_turn`` a backup, a flash or its K-line reader;
    #: ``passive_switch`` the operator; ``other_tester`` a scan tool. ``None`` while asking.
    quiet_reason: tx_gate.QuietReason | None = None
    #: Wall clock the freshness numbers above were measured against, stamped
    #: by the ``derive_*`` functions. Deriving from Parquet is the one part of
    #: ``/status`` that gets reused across requests (:class:`VehicleStateCache`)
    #: — carrying the derivation instant *inside* the state means no consumer
    #: can mistake a reused reading for a fresh one, whichever view or
    #: endpoint handed it over. ``None`` only for a state built by calling
    #: :func:`classify_vehicle_state` directly.
    derived_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        def _round(value: float | None) -> float | None:
            return None if value is None else round(value, 2)

        return {
            "state": self.state,
            "rpm": _round(self.rpm),
            "broadcast_rpm": _round(self.broadcast_rpm),
            "coolant_temp": _round(self.coolant_temp),
            "run_time": _round(self.run_time),
            "obd_freshness_seconds": _round(self.obd_freshness_seconds),
            "can_freshness_seconds": _round(self.can_freshness_seconds),
            "supply_voltage": _round(self.supply_voltage),
            "replay_id": self.replay_id,
            "passive": self.passive,
            "quiet_reason": self.quiet_reason,
            "derived_at": self.derived_at,
        }


def _fresh(age: float | None, threshold: float) -> bool:
    return age is not None and age <= threshold


def _ecm_stopped(ecm_age: float | None, obd_age: float | None) -> bool:
    if ecm_age is None or ecm_age <= ECM_SILENT_SECONDS:
        return False
    return obd_age is None or obd_age > ecm_age - ECM_ANSWERED_SINCE_SECONDS


def classify_vehicle_state(
    *,
    obd_rpm: float | None,
    broadcast_rpm: float | None,
    coolant_temp: float | None,
    run_time: float | None,
    obd_freshness_seconds: float | None,
    can_freshness_seconds: float | None,
    ecm_freshness_seconds: float | None,
    supply_voltage: float | None,
    supply_freshness_seconds: float | None,
    replay_id: str | None = None,
    passive: bool = False,
    quiet_reason: tx_gate.QuietReason | None = None,
    freshness_threshold_seconds: float = FRESHNESS_THRESHOLD_SECONDS,
    rpm_running_threshold: float = RPM_RUNNING_THRESHOLD,
) -> VehicleState:
    """Classify the live data source from a few derived signals.

    Pure function so the rule table is testable without spinning up the
    daemon.

    **Which rpm.** ``obd_rpm`` is the Mode 01 reading, ``broadcast_rpm`` the
    decoded broadcast one, already in rpm. The OBD value is used while OBD is
    fresh. Otherwise the broadcast value replaces it, **provided CAN is
    fresh**: during an all-DID capture the ECM stops answering Mode 01 *by
    design* (session 0xC0 and Mode 01 are mutually exclusive on this ECM), so
    "OBD stale" no longer implies a powered-down ECM, and a live broadcast rpm
    is direct evidence either way. A stale OBD rpm is no more informative
    than a missing one (observed 2026-08-07: a second scan tool took the
    tester session, and a 27 s stale 750 rpm held while the broadcast read
    781). A stale broadcast rpm is no better, which is why the fallback needs
    CAN freshness — the rule the live derivation used; the Parquet one did
    not (R03.1, recorded in the checklist). ``broadcast_rpm`` is required so
    that no caller can skip the fallback; pass ``None`` when there is none.

    **When the ECM stops (W12.C4).** ``ecm_freshness_seconds`` is the age of the
    ECM's own broadcast frame, ``None`` where no binding names it. Once that frame
    has been silent for ``ECM_SILENT_SECONDS``, the last OBD answer and the last
    broadcast rpm are from an ECM that has since stopped, so neither is evidence and
    the verdict does not wait out their ten seconds. An OBD answer from after the
    frame's last one overrules it.

    Precedence:

    1. ``replay`` overrides everything when a replay is running, even if
       OBD/CAN telemetry is also flowing — the replayed records ARE the
       OBD/CAN telemetry from the agent's perspective.
    2. If neither OBD nor CAN have refreshed within
       ``freshness_threshold_seconds``, the HAT's 12 V sense decides
       (:mod:`src.collection.vehicle_power`): a battery on the port is
       ``parked``; nothing on it (USB-C or UPS power, no vehicle) is
       ``bench``; no fresh reading, or one between the two, is ``no_data``.
       On the Xterra the bus sleeps at key-off, so a truck parked for hours
       has both buses silent; before the supply was read that was
       ``no_data``, described as "Pi probably disconnected", while the daemon
       was answering (2026-10-04). ``no_data`` now means the evidence is
       missing: no 12 V sense configured, or a reading that explains nothing.
       ``supply_voltage`` and ``supply_freshness_seconds`` are required, like
       ``broadcast_rpm``; pass ``None`` when there is no 12 V sense.
    3. RPM at or above ``rpm_running_threshold``, from fresh OBD or a fresh
       broadcast → ``engine_running``.
    4. OBD fresh but RPM missing or 0 → ``ignition_only`` (key on, engine
       off — OBD responds, RUN_TIME is 0).
    5. OBD stale but CAN fresh → ``engine_off`` (plugged into the bus
       but the ECM isn't responding to OBD, typical of full power-down).
    6. Anything else → ``unknown`` (caller should still trust the raw
       fields).

    **Passive (D03.30).** While ``passive`` (CANary is not transmitting), a
    stale OBD is CANary not *asking*, so rules 5 and 6 would be a confident
    ``engine_off`` at KOEO or with the engine running. Those two verdicts
    become ``passive`` instead — read ``can_freshness_seconds`` for whether
    the bus is alive. Verdicts that rest on evidence still stand: a fresh
    broadcast rpm is still ``engine_running``, an OBD answer from before the
    arm is still fresh for its window, and silence on both buses is still
    ``no_data``. ``passive`` rides on every verdict so an ``engine_running``
    under passive says so too. The derivations below read it from
    :mod:`src.collection.tx_gate`, so no caller can forget it.
    """
    obd_fresh = _fresh(obd_freshness_seconds, freshness_threshold_seconds)
    can_fresh = _fresh(can_freshness_seconds, freshness_threshold_seconds)

    supply_fresh = _fresh(supply_freshness_seconds, freshness_threshold_seconds)
    supply = supply_voltage if supply_fresh else None
    fresh_broadcast_rpm = broadcast_rpm if can_fresh else None
    rpm = obd_rpm
    rpm_from_broadcast = False
    if not (obd_fresh and obd_rpm is not None) and fresh_broadcast_rpm is not None:
        rpm = fresh_broadcast_rpm
        rpm_from_broadcast = True

    if replay_id is not None:
        return VehicleState(
            state="replay",
            rpm=rpm,
            broadcast_rpm=fresh_broadcast_rpm,
            coolant_temp=coolant_temp,
            run_time=run_time,
            obd_freshness_seconds=obd_freshness_seconds,
            can_freshness_seconds=can_freshness_seconds,
            supply_voltage=supply,
            replay_id=replay_id,
            passive=passive,
            quiet_reason=quiet_reason,
        )

    if _ecm_stopped(ecm_freshness_seconds, obd_freshness_seconds):
        obd_fresh = rpm_from_broadcast = False
        fresh_broadcast_rpm = None
    engine_evidence_fresh = obd_fresh or rpm_from_broadcast

    if not obd_fresh and not can_fresh:
        port = classify_supply(supply)
        state: VehicleStateName = (
            "parked" if port == "vehicle" else "bench" if port == "bench" else "no_data"
        )
    elif engine_evidence_fresh and rpm is not None and rpm >= rpm_running_threshold:
        state = "engine_running"
    elif obd_fresh and (rpm is None or rpm == 0):
        state = "ignition_only"
    elif can_fresh and not obd_fresh:
        state = "engine_off"
    else:
        state = "unknown"
    if passive and state in ("engine_off", "unknown"):
        state = "passive"

    return VehicleState(
        state=state,
        rpm=rpm,
        broadcast_rpm=fresh_broadcast_rpm,
        coolant_temp=coolant_temp,
        run_time=run_time,
        obd_freshness_seconds=obd_freshness_seconds,
        can_freshness_seconds=can_freshness_seconds,
        supply_voltage=supply,
        passive=passive,
        quiet_reason=quiet_reason,
    )


class EngineEvidence(Protocol):
    """What :func:`engine_running_evidence` reads: a verdict, the rpm it used,
    and the broadcast rpm **already gated on CAN freshness** (``None`` when
    absent or stale). :class:`VehicleState` is one; so is the ROM backup's
    ``VehicleReading``."""

    @property
    def state(self) -> str: ...

    @property
    def rpm(self) -> float | None: ...

    @property
    def broadcast_rpm(self) -> float | None: ...


def engine_running_evidence(
    reading: EngineEvidence, *, rpm_running_threshold: float = RPM_RUNNING_THRESHOLD
) -> str | None:
    """Why the engine counts as running, or ``None`` (R29.14).

    The one definition for anything that must not proceed with the engine
    running — the non-volatile write guard and the ROM backup. The
    classifier's verdict, **or** a fresh broadcast engine speed at or above the
    running threshold whatever the verdict says. The classifier prefers a fresh
    OBD rpm, so a last OBD ``0`` keeps the verdict at ``ignition_only`` for up
    to :data:`FRESHNESS_THRESHOLD_SECONDS` after a start while the broadcast
    already reads 800; a gate that read only the verdict would pass then.

    ``None`` is not proof the engine is stopped: it says only that none of the
    evidence here shows it running. Callers still require their own positive
    state (``ignition_only``, a fresh OBD answer, rpm 0).
    """
    broadcast = reading.broadcast_rpm
    if broadcast is not None and broadcast >= rpm_running_threshold:
        return (
            f"broadcast engine speed {broadcast:.0f} rpm >= "
            f"{rpm_running_threshold:.0f} (vehicle_state {reading.state})"
        )
    if reading.state == "engine_running":
        rpm = "" if reading.rpm is None else f", rpm {reading.rpm:.0f}"
        return f"vehicle_state engine_running{rpm}"
    return None


class _ReplayStatusLike(Protocol):
    @property
    def running(self) -> bool: ...

    @property
    def replay_id(self) -> str | None: ...


class ReplayStatusSource(Protocol):
    """What the derivations read from a replay controller."""

    def status(self) -> _ReplayStatusLike: ...


def running_replay_id(replay_controller: ReplayStatusSource | None) -> str | None:
    """The in-flight replay's id, or ``None`` when no replay is running."""
    if replay_controller is None:
        return None
    replay_state = replay_controller.status()
    return replay_state.replay_id if replay_state.running else None


def derive_from_inputs(
    inputs: Mapping[str, float | None],
    replay_id: str | None,
    now: datetime,
    *,
    passive: bool | None = None,
) -> VehicleState:
    """Classify from ``LiveFeatureSource.vehicle_state_inputs`` (no I/O).

    The one in-memory derivation, used by both ``/status`` (when a live
    source is wired) and the inference gate. ``broadcast_rpm`` is already in
    rpm there — ``vehicle_state_inputs`` scales the raw counts. ``passive``
    defaults to :func:`src.collection.tx_gate.is_passive` (tests override).
    """
    quiet = tx_gate.quiet_reason()
    return replace(
        classify_vehicle_state(
            obd_rpm=inputs.get("rpm"),
            broadcast_rpm=inputs.get("broadcast_rpm"),
            coolant_temp=inputs.get("coolant_temp"),
            run_time=inputs.get("run_time"),
            obd_freshness_seconds=inputs.get("obd_freshness_seconds"),
            can_freshness_seconds=inputs.get("can_freshness_seconds"),
            ecm_freshness_seconds=inputs.get("ecm_freshness_seconds"),
            supply_voltage=inputs.get("supply_voltage"),
            supply_freshness_seconds=inputs.get("supply_freshness_seconds"),
            replay_id=replay_id,
            passive=quiet is not None if passive is None else passive,
            quiet_reason=quiet if passive is None else None,
        ),
        derived_at=now.isoformat(),
    )


class LiveStateSource(Protocol):
    def vehicle_state_inputs(self, now: datetime) -> Mapping[str, float | None]: ...


def derive_from_live_source(
    live_source: LiveStateSource,
    *,
    replay_controller: ReplayStatusSource | None,
    now: datetime | None = None,
) -> VehicleState:
    """:func:`derive_from_inputs` over a live feature source and a replay
    controller — what every in-memory caller actually has in hand."""
    now_dt = datetime.now(UTC) if now is None else now
    return derive_from_inputs(
        live_source.vehicle_state_inputs(now_dt), running_replay_id(replay_controller), now_dt
    )


def _row_timestamp(raw: object) -> datetime | None:
    if isinstance(raw, str):
        try:
            return parse_iso_utc(raw)
        except ValueError:
            return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=UTC)
    return None


def derive_from_latest_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    replay_id: str | None,
    now: datetime,
    passive: bool | None = None,
) -> VehicleState:
    """Classify from a session's latest-per-channel rows (the Parquet variant).

    ``rows`` is what ``dashboard.readers.read_latest_per_channel`` returns:
    one ``{source, channel, value, timestamp}`` per channel. The read stays
    with the caller, so this module does no I/O.

    ``decoded`` rows count as CAN liveness: broadcast decode never stops, even
    when Mode 01 is dark — which it is *by ECU design* during an all-DID
    capture. The reader decodes them on read from the raw frames (P02.8:
    nothing stores them), so a session recorded after 2026-09-26 still yields
    broadcast rpm here. ``decoded:ECM_RPM`` carries raw counts and is scaled
    with the binding through the shared accessor (never a local constant).
    """
    quiet = tx_gate.quiet_reason()
    obd_rpm: float | None = None
    decoded_rpm: float | None = None
    coolant: float | None = None
    run_time: float | None = None
    obd_latest_ts: datetime | None = None
    can_latest_ts: datetime | None = None
    supply: float | None = None
    supply_ts: datetime | None = None

    for row in rows:
        source = row.get("source")
        channel = row.get("channel")
        value = row.get("value")
        ts = _row_timestamp(row.get("timestamp"))
        if source == "obd":
            if ts is not None and (obd_latest_ts is None or ts > obd_latest_ts):
                obd_latest_ts = ts
            if isinstance(value, (int, float)):
                if channel == "RPM":
                    obd_rpm = float(value)
                elif channel == "COOLANT_TEMP":
                    coolant = float(value)
                elif channel == "RUN_TIME":
                    run_time = float(value)
        elif source == "sensor" and channel == SUPPLY_VOLTAGE_CHANNEL:
            if isinstance(value, (int, float)) and ts is not None:
                supply, supply_ts = float(value), ts
        elif source in ("can", "decoded"):
            if ts is not None and (can_latest_ts is None or ts > can_latest_ts):
                can_latest_ts = ts
            if (
                source == "decoded"
                and channel == BROADCAST_RPM_CHANNEL
                and isinstance(value, (int, float))
            ):
                decoded_rpm = float(value)

    obd_freshness = (now - obd_latest_ts).total_seconds() if obd_latest_ts is not None else None
    can_freshness = (now - can_latest_ts).total_seconds() if can_latest_ts is not None else None
    supply_freshness = (now - supply_ts).total_seconds() if supply_ts is not None else None
    broadcast_rpm = (
        None
        if decoded_rpm is None
        else physical_value(decoded_rpm, f"decoded:{BROADCAST_RPM_CHANNEL}")
    )
    return replace(
        classify_vehicle_state(
            obd_rpm=obd_rpm,
            broadcast_rpm=broadcast_rpm,
            coolant_temp=coolant,
            run_time=run_time,
            obd_freshness_seconds=obd_freshness,
            can_freshness_seconds=can_freshness,
            # Stored frames are changes only, so their age is not the ECM's silence.
            ecm_freshness_seconds=None,
            supply_voltage=supply,
            supply_freshness_seconds=supply_freshness,
            replay_id=replay_id,
            passive=quiet is not None if passive is None else passive,
            quiet_reason=quiet if passive is None else None,
        ),
        derived_at=now.isoformat(),
    )


#: How long one derived :class:`VehicleState` may be reused across ``/status``
#: requests. Deriving it reads the newest session's Parquet chunks and is
#: essentially the entire cost of the payload — measured 2026-09-17 on a
#: 486-chunk session: 390 ms of a 400 ms build on the dev laptop, and the Pi
#: served the full payload in 1.3–2.6 s. Deliberately far below the
#: classifier's own :data:`FRESHNESS_THRESHOLD_SECONDS` (10 s), so reuse cannot
#: change a verdict that a single slow request would not have changed anyway,
#: and ``VehicleState.derived_at`` reports the age regardless.
VEHICLE_STATE_TTL_SECONDS = 2.0
#: The same when a live source answers from memory, in milliseconds: long enough only
#: for the two ``/status`` views of one instant to agree.
LIVE_VEHICLE_STATE_TTL_SECONDS = 0.5


class VehicleStateCache:
    """One derived vehicle state, shared by every ``/status`` view.

    Owned by the route registration, so no caller has to remember to pass it
    and both views necessarily read the same object: the compact poller and
    the full payload cannot report different vehicle states. Repeat polls pay
    one Parquet read per :data:`VEHICLE_STATE_TTL_SECONDS` instead of one per
    request, which is what makes a 1 Hz watchdog poll affordable on the Pi.

    Not used by the replay guard (``POST /control/replay``), which is a
    one-shot decision rather than a poll and reads fresh.
    """

    def __init__(self, ttl_seconds: float = VEHICLE_STATE_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._entry: tuple[float, VehicleState] | None = None
        self._lock = threading.Lock()

    def get(self, derive: Callable[[], VehicleState]) -> VehicleState:
        """The cached state, or ``derive()`` when it has aged past the TTL."""
        entry = self._entry
        if entry is not None and time.monotonic() - entry[0] < self._ttl:
            return entry[1]
        # Derivation reads and combines recent Parquet chunks.  Keep it under
        # the refresh lock so simultaneous compact/full status requests after
        # expiry share one disk scan rather than all starting the same costly
        # work.  Recheck after acquiring because another request may have
        # refreshed while this thread waited.
        with self._lock:
            entry = self._entry
            if entry is not None and time.monotonic() - entry[0] < self._ttl:
                return entry[1]
            state = derive()
            self._entry = (time.monotonic(), state)
        return state


__all__ = [
    "BROADCAST_RPM_CHANNEL",
    "ECM_SILENT_SECONDS",
    "ECM_SILENT_STATES",
    "ENGINE_ON_STATES",
    "FRESHNESS_THRESHOLD_SECONDS",
    "IDLE_STATES",
    "KEY_ON_STATES",
    "QUIET_STATES",
    "RPM_RUNNING_THRESHOLD",
    "SCORABLE_STATES",
    "UNTRUSTED_STATES",
    "LIVE_VEHICLE_STATE_TTL_SECONDS",
    "VEHICLE_STATE_TTL_SECONDS",
    "EngineEvidence",
    "VehicleState",
    "VehicleStateCache",
    "VehicleStateName",
    "classify_vehicle_state",
    "derive_from_inputs",
    "derive_from_latest_rows",
    "derive_from_live_source",
    "engine_running_evidence",
    "running_replay_id",
]
