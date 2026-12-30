"""When each request is due: the rate policy (pure in request, spec and profile
view), due times on the window grid, miss back-off and generation replans.

Part of the ``obd_scheduler`` package (R02.10).
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Container, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.collection import capture_generation, capture_lifetime, tuning_profile
from src.collection.obd_registry import PollTier
from src.collection.obd_scheduler.requests import (
    PollRequest,
    PollRequestState,
    RequestFilter,
)
from src.collection.obd_scheduler.spec import (
    CanObdSpec,
    _bus_budget_requests_per_second,
)
from src.decode.dids import MEMORY_SOURCE
from src.operating import ENGINE_RUNNING_MIN_RPM

if TYPE_CHECKING:
    from src.collection.profile_view import ProfileView

log = logging.getLogger(__name__)


AUTO_MISS_BACKOFF_SECONDS = 30.0


#: Miss back-off for a *priority* request (``CanObdSpec.priority_channels``,
#: or the active capture profile's own ``priority_channels``) that has
#: answered before. Operator decision 2026-10-13 (A05.8): the priority PIDs
#: are what the segmenter gates on and what plausibility's freshness check
#: watches, and a 30 s back-off after one missed poll is the dominant term in
#: how long a real dropout takes to see. On the calibration drives the
#: priority PIDs' answering-time gaps reached 64.8 s (RPM) and 69.1 s
#: (THROTTLE_POS), two 30 s back-offs back to back, which is why
#: ``plausibility.yaml``'s fast tier reads 33 s (threshold 99 s). A priority
#: request is already first in line for a slot, so its retry costs one slot
#: per 10 s of silence, not bus time stolen from the rest. Never-answered
#: requests keep the escalation from ``AUTO_MISS_BACKOFF_SECONDS``: this is
#: about a channel that answered going quiet, not about probing support.
PRIORITY_MISS_BACKOFF_SECONDS = 10.0


#: A focused high-rate capture has already established that every selected
#: channel answers.  One transient miss must not erase 30 seconds of that
#: channel (roughly 450 samples at 15 Hz), so retry quickly and escalate only
#: if the channel keeps missing.  Normal collection retains the conservative
#: retries above (30 s; 10 s for a priority request).
CAPTURE_MISS_BACKOFF_SECONDS = 1.0


#: Ceiling for the escalating backoff applied to a request the ECU has *never*
#: answered (see ``_miss_backoff_seconds``). The ``auto`` PID set probes every
#: decoder in the catalog, so a dozen-odd PIDs this ECU simply doesn't support
#: is normal — at the flat 30 s backoff they each re-probe twice a minute
#: forever, and every probe costs a full request slot plus its timeout. That
#: is bus time stolen from PIDs that do answer.
MAX_MISS_BACKOFF_SECONDS = 900.0


TIER_RATE_FACTORS: dict[PollTier, float] = {
    "fast": 1.0,
    "medium": 1.0 / 3.0,
    "slow": 1.0 / 15.0,
    "on_demand": 0.0,
}


def _update_response_state(
    state: PollRequestState,
    *,
    emitted: bool,
    now: float,
    priority: bool,
    focused_capture: bool = False,
) -> float:
    """Record one attempt's outcome; a miss sets the back-off.

    Returns the back-off the miss set, in seconds (0 for an answered attempt).

    ``priority`` is required, not defaulted: whether the request is in the
    priority lane decides its back-off (``PRIORITY_MISS_BACKOFF_SECONDS``),
    so every caller has to say which it is (:func:`request_is_priority`).
    """
    if emitted:
        state.missed_responses = 0
        state.suppressed_until = 0.0
        state.missed_at = None
        return 0.0
    state.missed_responses += 1
    state.missed_at = now
    backoff = _miss_backoff_seconds(state, focused_capture=focused_capture, priority=priority)
    state.suppressed_until = now + backoff
    state.backoffs += 1
    return backoff


def _ledger_members(request: PollRequest) -> tuple[str, ...]:
    """The decoded channels one answer to ``request`` yields, when that is not
    just the request's own channel: a memory window's ``mem:<NAME>`` readings."""
    if request.memory_read is None:
        return ()
    return tuple(f"{MEMORY_SOURCE}:{channel.name}" for channel in request.memory_read.channels)


def note_attempt(index: int, request: PollRequest, state: PollRequestState, now: float) -> None:
    """One send of ``request``: the scheduler's counters and the capture ledger.

    The only place a request state's ``requests_sent`` moves, so the capture
    ledger cannot miss a send (D03.70; ``tests/test_capture_request_ledger.py``
    refuses a bare increment anywhere in the loop).
    """
    state.last_requested_at = now
    state.sent_generation = capture_generation.current()
    state.requests_sent += 1
    if capture_lifetime.is_active() and tuning_profile.request_eligible(index, request):
        capture_lifetime.attempt(
            request.channel, now, kind=request.kind, members=_ledger_members(request)
        )


def note_miss(  # noqa: PLR0913
    index: int,
    request: PollRequest,
    state: PollRequestState,
    *,
    now: float,
    kind: str,
    nrc: int | None = None,
    back_off: bool = True,
) -> None:
    """One send of ``request`` that did not become an observation.

    The only place a request state's ``timeouts``, ``negative_responses`` or
    ``batch_failures`` moves, and where the miss back-off is set, so the
    scheduler's counters, the back-off and the capture ledger (D03.70) all
    describe the same event. ``kind`` is a ``capture_lifetime.MISS_*``:

    * ``timeout`` and ``negative_response`` are evidence about this request
      and set the back-off (unless ``back_off`` is False: a silent liveness
      probe is the ECU still asleep, not evidence about this channel);
    * ``batch_failure`` and ``batch_unparsed`` are sends a batch swallowed;
      nobody is credited or penalised, so no back-off is set.

    Neither is a request that something else interrupted: when the capture generation
    moved between the send and the miss, the ECM's session was taken in between. A RAM
    table read did that to SPEED, whose 30 s back-off then held up the reload that needs
    a road speed (2026-12-29).
    """
    if kind == capture_lifetime.MISS_TIMEOUT:
        state.timeouts += 1
    elif kind == capture_lifetime.MISS_NEGATIVE_RESPONSE:
        state.negative_responses += 1
    elif kind in (capture_lifetime.MISS_BATCH_FAILURE, capture_lifetime.MISS_BATCH_UNPARSED):
        state.batch_failures += 1
        back_off = False
    else:
        raise ValueError(f"unknown miss kind {kind!r}")
    if nrc is not None:
        state.last_negative_response_code = nrc
    if state.sent_generation not in (None, capture_generation.current()):
        back_off = False
    backoff = 0.0
    selected = tuning_profile.request_eligible(index, request)
    if back_off:
        backoff = _update_response_state(
            state,
            emitted=False,
            now=now,
            priority=request_is_priority(request),
            focused_capture=tuning_profile.is_active() and selected,
        )
    if selected:
        capture_lifetime.miss(
            request.channel,
            now,
            kind=kind,
            nrc=nrc,
            backoff_s=backoff,
            request_kind=request.kind,
            members=_ledger_members(request),
        )


def request_is_priority(request: PollRequest) -> bool:
    """Whether ``request`` is in the priority lane right now: the active
    capture profile's decision, else the spec's (``request.priority``) — the
    same resolution slot selection uses."""
    return tuning_profile.priority_channel(request.channel, request.priority)


def _miss_backoff_seconds(
    state: PollRequestState, *, priority: bool, focused_capture: bool = False
) -> float:
    """Backoff to apply after a missed response.

    A request that has answered at least once normally keeps the flat
    ``AUTO_MISS_BACKOFF_SECONDS``, or ``PRIORITY_MISS_BACKOFF_SECONDS`` when it
    is a priority request (operator decision 2026-10-13).  During a focused
    high-rate capture that would turn one transient timeout into a
    30-second hole, so capture-owned channels retry after one second and
    exponentially approach that ceiling only when misses continue.

    A request that has *never* answered is a different thing: on the ``auto``
    PID set the catalog is probed wholesale, so unsupported PIDs are expected
    and permanent. Doubling their backoff up to ``MAX_MISS_BACKOFF_SECONDS``
    stops them re-probing twice a minute forever and hands the reclaimed
    request slots (and their timeout stalls) back to channels that answer.
    They are never retired outright — a PID gated behind a warm engine or an
    ECU that only answers in a particular state still gets a periodic probe.
    """
    if state.last_response_at is not None:
        ceiling = PRIORITY_MISS_BACKOFF_SECONDS if priority else AUTO_MISS_BACKOFF_SECONDS
        if focused_capture:
            exponent = min(max(state.missed_responses - 1, 0), 20)
            return min(CAPTURE_MISS_BACKOFF_SECONDS * (2.0**exponent), ceiling)
        return ceiling
    # Clamped before the exponentiation: float ** big raises OverflowError.
    exponent = min(max(state.missed_responses - 1, 0), 20)
    return min(AUTO_MISS_BACKOFF_SECONDS * (2.0**exponent), MAX_MISS_BACKOFF_SECONDS)


#: Request kinds whose cadence and miss back-off the active capture profile
#: sets (``_request_rate_hz``). DTC and Mode 06 polls run on fixed intervals of
#: their own; freeze frames and identification are one-shots.
PROFILE_CADENCE_KINDS: frozenset[str] = frozenset({"pid", "did", "memory"})


def replan_for_generation(
    requests: Sequence[PollRequest],
    states: Sequence[PollRequestState],
    spec: CanObdSpec,
    now: float,
    *,
    profile_gated: bool,
) -> int:
    """Re-plan every selected request under the profile now in force (D05.1).

    A request's ``next_due_at`` and ``suppressed_until`` were computed under the
    *previous* generation's profile. Carried across a switch, they hold a
    member back by a schedule nobody asked for any more: on 2026-09-23 six of
    the eight `tuning` DIDs waited 37.5 s, because `default` reads a DID once
    per 60 s window and their next `default` window was still 37.5 s off. A
    DID `default` does not poll (0x1209) had no stale due time and started at
    once. Reproduced on the fake clock in ``tests/test_capture_start_latency.py``.

    So a new generation starts every selected member now, exactly as a loop
    start does, and re-derives a miss back-off under the new policy (a
    `default` 30 s bench becomes a capture's 1 s retry). Neither is ever
    lengthened. A back-off still standing on its own evidence (a channel
    that has never answered) is kept, and a request whose rate was zero when
    planned (``suppressed_until`` is infinite) is not revived here.

    "Selected" is the active profile's selection when ``profile_gated`` (the
    same gate the loop applies), else every request.

    Returns how many requests were brought forward.
    """
    moved = 0
    for index, (request, state) in enumerate(zip(requests, states, strict=True)):
        if request.kind not in PROFILE_CADENCE_KINDS:
            continue
        member = tuning_profile.request_eligible(index, request)
        if profile_gated and not member:
            continue
        if state.suppressed_until == float("inf") or _request_rate_hz(request, spec) <= 0.0:
            continue
        before = (state.next_due_at, state.suppressed_until)
        if request.in_session_window:
            # A window member's grid restarts here, where the generation's
            # first window anchors the cycle grid. Carried over (``min``), a
            # stale due time kept its old phase, and the members' order in the
            # window and whether they made each window at all depended on
            # where in the cycle the switch fell and on the plan index the
            # stale time came from (E09.1 verification, 2026-10-16).
            state.next_due_at = now
        else:
            state.next_due_at = min(state.next_due_at, now)
        if state.suppressed_until > now and state.missed_at is not None:
            # The same policy the loop applies to the next miss.
            focused = tuning_profile.is_active() and member
            rederived = state.missed_at + _miss_backoff_seconds(
                state, focused_capture=focused, priority=request_is_priority(request)
            )
            state.suppressed_until = min(state.suppressed_until, rederived)
        if (state.next_due_at, state.suppressed_until) != before:
            moved += 1
    return moved


def rearm_on_engine_start(
    requests: Sequence[PollRequest],
    states: Sequence[PollRequestState],
    now: float,
) -> int:
    """Lift every miss back-off when the engine starts; returns how many moved.

    A back-off is evidence about a channel *in the state it was probed in*.
    Some channels are state-gated: on 2026-09-20 the Xterra ECM left
    TIMING_ADVANCE (PID 0x0E) out of every batched answer through 35 minutes
    of key-on-engine-off. The miss back-off for a request that has never
    answered doubles to ``MAX_MISS_BACKOFF_SECONDS``, so after the engine
    started TIMING_ADVANCE stayed silent for another 9.9-10.9 minutes. The
    first running RPM row came 593 s before the first TIMING_ADVANCE row, and
    the start itself fell inside a 61.7 s gap before that. It read 0.47/s over
    a drive whose other fast channels read 0.78/s (both counts over the whole
    session). On the fake clock the same 35-minute KOEO left it silent
    10.6 minutes past the start. The regression test pins a shorter case
    (``tests/test_default_profile_core_rate.py``).

    Which reading is a start is :class:`EngineStartLatch`'s decision: once per
    real engine-off, never on RPM flapping across the running floor.

    An engine start is new evidence for every backed-off channel, so each one
    is due now. ``missed_responses`` is kept: a channel that is still silent
    with the engine running goes straight back to the back-off it had
    earned. The cost is one probe per channel per engine start, and a probe
    that rides a Mode 01 batch costs nothing more than its identifier byte.

    Requests parked at ``inf`` (rate zero) are not revived, and neither are
    DTC, service or freeze-frame polls, which run on their own intervals.
    """
    moved = 0
    for request, state in zip(requests, states, strict=True):
        if request.kind not in PROFILE_CADENCE_KINDS or state.missed_at is None:
            continue
        if not now < state.suppressed_until < float("inf"):
            continue
        state.suppressed_until = now
        state.next_due_at = min(state.next_due_at, now)
        moved += 1
    return moved


#: An answer after this long without any shows the ECM was silent, not one channel.
ECM_SILENCE_SECONDS = 3.0
#: ...if this many other channels it had answered were missed meanwhile. One that went
#: silent by itself can hold up the loop with its own timeouts.
MIN_SILENT_CHANNELS = 2


def rearm_after_silence(
    requests: Sequence[PollRequest],
    states: Sequence[PollRequestState],
    now: float,
    *,
    since: float,
) -> int:
    """Lift the back-offs earned while the ECM answered nothing; returns how many moved.

    Every request that is asked while the key is off is missed, which says nothing about
    its channel. Without this a key turned back on within 30 s left whichever channel was
    asked last silent for the rest of that time. ``since`` is the last answer before the
    silence: a miss from before it is evidence, and its back-off stands. So does that of a
    channel the ECM has never answered: probing a run of those is also a silence.
    """
    missed = [
        state
        for request, state in zip(requests, states, strict=True)
        if request.kind in PROFILE_CADENCE_KINDS
        and state.responses
        and state.missed_at is not None
        and state.missed_at > since
    ]
    if len(missed) < MIN_SILENT_CHANNELS:
        return 0
    held = [state for state in missed if now < state.suppressed_until < float("inf")]
    for state in held:
        state.suppressed_until = now
        state.next_due_at = min(state.next_due_at, now)
    return len(held)


#: How long the engine must read *off* before the next start counts as one.
#: "Off" is the project's KOEO definition: RPM exactly 0 with OBD answering
#: (``vehicle_state``'s ``ignition_only``). Readings between 0 and
#: ``ENGINE_RUNNING_MIN_RPM`` (cranking, a stumble) are neither off nor
#: running. The hold is the first miss back-off step: an engine-off shorter
#: than that cannot have earned a back-off longer than it, so re-probing
#: after it gains nothing.
ENGINE_OFF_HOLD_SECONDS = AUTO_MISS_BACKOFF_SECONDS


@dataclass
class EngineStartLatch:
    """Recognises an engine start from RPM readings, once per real engine-off.

    A start is a running reading (RPM >= ``ENGINE_RUNNING_MIN_RPM``) after
    RPM has read 0 for at least ``ENGINE_OFF_HOLD_SECONDS`` since the last
    running reading. Without the hold, every upward crossing of the running
    floor was a start. RPM flapping 390/410 on alternate reads re-probed a
    never-answering PID 150 times in 300 s instead of 4. At a batch size of 1
    the probes took RPM from 297 reads to 200 (verifier, 2026-09-26).

    A loop that starts with the engine running has seen no engine-off, so its
    first running reading is not a start.
    """

    #: First RPM == 0 reading since the last running reading, else ``None``.
    off_since: float | None = None
    armed: bool = False

    def observe(self, rpm: float, now: float) -> bool:
        """Feed one RPM reading; ``True`` when it is an engine start."""
        if rpm >= ENGINE_RUNNING_MIN_RPM:
            started = self.armed
            self.armed = False
            self.off_since = None
            return started
        if rpm == 0:
            if self.off_since is None:
                self.off_since = now
            if now - self.off_since >= ENGINE_OFF_HOLD_SECONDS:
                self.armed = True
        return False


def _initial_request_states(
    requests: list[PollRequest],
    spec: CanObdSpec,
    now: float,
    *,
    selected: RequestFilter | None = None,
) -> list[PollRequestState]:
    """Fresh states, the requests' first due times one budget slot apart.

    ``selected`` is the profile gate the loop applies (``None``: every
    request is pollable). Only a selected request takes a slot in the
    stagger; the rest start due now, which costs nothing while the gate
    holds them and is what a profile switch replans them to anyway
    (:func:`replan_for_generation`). The stagger used to be the plan
    *index*, and the plan is the union of every saved profile, so a
    profile nobody had armed moved every later request's first due time:
    one ``twin`` memory window that ``tuning`` never reads moved
    ``tuning``'s first DTC poll by a slot, which moved its Mode 01 round
    grid against its 0.5 s window grid, and cost RPM 7 % of its reads on
    the fake clock (440 -> 410 in 120 s, E09.1 verification, 2026-10-16).
    """
    if not requests:
        return []
    spacing = 1.0 / _bus_budget_requests_per_second(spec)
    states: list[PollRequestState] = []
    rank = 0
    for index, request in enumerate(requests):
        if selected is None or selected(index, request):
            states.append(PollRequestState(next_due_at=now + rank * spacing))
            rank += 1
        else:
            states.append(PollRequestState(next_due_at=now))
        if _request_rate_hz(request, spec) <= 0.0:
            states[-1].suppressed_until = float("inf")
    return states


def _request_rate_hz(
    request: PollRequest, spec: CanObdSpec, view: ProfileView | None = None
) -> float:
    """The rate policy: pure in ``(request, spec, view)`` (R02.3).

    ``view`` is the capture profile whose policy applies — the active one
    (``tuning_profile.view()``) when omitted, a candidate for the preview.
    """
    if request.kind == "dtc":
        # Fixed cadence (Task 1.3), independent of `poll_rate_hz`/tier
        # scaling — the DTC poll doesn't get faster just because the fast
        # telemetry tier does.
        interval = spec.dtc_poll_interval_seconds
        return 0.0 if interval <= 0 else 1.0 / interval
    if request.kind == "service":
        # Same fixed-cadence model as `dtc` above (Task 3.1), own knob.
        interval = spec.service_poll_interval_seconds
        return 0.0 if interval <= 0 else 1.0 / interval
    if view is None:
        view = tuning_profile.view()
    base = max(float(spec.poll_rate_hz), 0.001)
    rate = base * TIER_RATE_FACTORS.get(request.poll_tier, TIER_RATE_FACTORS["medium"])
    if request.in_session_window:
        # An all-DID capture needs its rate sayable too. Outside a capture
        # this returns None and DID cadence stays the window controller's
        # business, as before.
        absolute = view.request_absolute_rate_hz(request)
        weight = view.session_rate_weight(request)
        if spec.did_session is not None and not view.profile.did_continuous:
            # A window is the only opportunity to sample this DID. Weight 1
            # therefore means every window (not the ordinary medium tier),
            # and a fractional weight skips boundaries. More than 1 cannot
            # create a second read inside one window.
            window_period = view.did_window_period(spec.did_session)
            wanted = absolute if absolute is not None else weight / window_period
            return min(wanted, 1.0 / window_period)
        if absolute is not None:
            return absolute
        rate *= weight
    if request.kind == "pid":
        # A weight is a relative share within the selected profile; 1.0 is
        # byte-for-byte the historic tier cadence.
        #
        # A capture profile may pin an absolute rate instead. The relative
        # model tops out at `poll_rate_hz` (1.0) per channel however much bus
        # budget exists, which is not a rate a tuning capture can be expressed
        # in — see CaptureProfile.target_rate_hz.
        absolute = view.absolute_rate_hz(request.channel)
        if absolute is not None:
            return absolute

        weight, uniform_cadence = view.rate_policy(request.channel)
        if uniform_cadence:
            # Tiers exist so a minute-scale signal doesn't burn budget at a
            # fast channel's cadence — a monitoring optimization. A capture
            # round is a *sample*: the operator picked these channels to see
            # them together, so they all run at the base cadence or they can
            # never share a round.
            rate = base
        rate *= weight
    return rate


def _request_interval_seconds(
    request: PollRequest, spec: CanObdSpec, view: ProfileView | None = None
) -> float:
    rate = _request_rate_hz(request, spec, view)
    if rate <= 0.0:
        return float("inf")
    return 1.0 / rate


def _next_request_due_at(
    request: PollRequest,
    state: PollRequestState,
    spec: CanObdSpec,
    *,
    served_at: float | None = None,
) -> float:
    """The next due time on the request's grid.

    ``served_at`` is the instant the request counts as served when that is
    not the issue instant: a memory read a session window holds back to its
    end is served by that window, so its grid steps from the window's opening
    (B08.4). Measured from the late issue instant instead, a read issued a few
    milliseconds past its next grid point skipped a whole period, and a 4 s
    window plan read the spark window every other window on the fake clock.
    """
    view = tuning_profile.view()
    interval = _request_interval_seconds(request, spec, view)
    if interval == float("inf"):
        return float("inf")
    now = time.monotonic() if served_at is None else served_at
    # Every cadence is a grid: advance from the due time just served and skip
    # whole missed periods (never a catch-up burst). Anchoring on the request
    # instant instead adds every delay to every later period, and it did so
    # twice over (D03.34, 2026-09-26):
    #
    # - A windowed DID was found a few milliseconds late at each boundary, so
    #   a 4 Hz plan silently skipped every other window.
    # - A round member may be issued up to one period *before* its due time
    #   (``_select_next_due_request``). Anchored on that instant, the advance
    #   recurred every cycle, so a slower request's interval collapsed to a
    #   whole number of round periods. Medium PIDs planned at 3.0 s ran every
    #   2.4 s under a 0.8 s round: +22 % on the fake clock. A request delayed
    #   instead (a DID window, a timed-out single, a busy budget slot) lost
    #   the delay from every later period.
    next_due = state.next_due_at + interval
    if next_due <= now:
        next_due += (math.floor((now - next_due) / interval) + 1) * interval
    return max(next_due, state.suppressed_until)


def _next_due_at(
    requests: list[PollRequest],
    states: list[PollRequestState],
    now: float,
    *,
    eligible: RequestFilter | None = None,
    among: Container[int] | None = None,
) -> float | None:
    due_times = [
        state.next_due_at
        for index, (request, state) in enumerate(zip(requests, states, strict=True))
        if not _is_request_suppressed(state, now)
        and (among is None or index in among)
        and (eligible is None or eligible(index, request))
    ]
    return min(due_times) if due_times else None


def _next_unsuppressed_at(
    requests: list[PollRequest],
    states: list[PollRequestState],
    now: float,
    *,
    eligible: RequestFilter | None = None,
) -> float | None:
    """Earliest instant a currently backed-off eligible request re-arms.

    The wake deadline when nothing is pollable *yet*: without it the loop
    idled on its flat tick and noticed a lifted backoff up to a tick late.
    Requests parked at ``inf`` (rate zero) never count.
    """
    ends = [
        state.suppressed_until
        for index, (request, state) in enumerate(zip(requests, states, strict=True))
        if _is_request_backed_off(state, now) and (eligible is None or eligible(index, request))
    ]
    return min(ends) if ends else None


def _is_request_suppressed(state: PollRequestState, now: float) -> bool:
    return state.suppressed_until > now


def _is_request_backed_off(state: PollRequestState, now: float) -> bool:
    return _is_request_suppressed(state, now) and state.suppressed_until != float("inf")
