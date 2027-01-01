"""RAM reads on an ECM that refuses them in the DID session (W12.E5)."""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from src.collection.can_obd_io import QueryResult
from src.collection.capture_profiles import CaptureProfile
from src.collection.isotp import ObdResponse
from src.collection.obd_reading import ObdReading
from src.collection.obd_scheduler import PollRequest
from src.collection.obd_scheduler.spec import SessionControlResult
from src.collection.window_session import RETRY_SECONDS, WindowSession
from src.decode.dids import did_access
from src.validation.scripted_ecu import SessionReply
from tests.capture_builders import CYCLE_S, MEMORY, MODE01, window_profile, window_run
from tests.capture_round_fakes import FakeClock, install_clock

CONTINUOUS = {
    "mode01": {},
    "mode01_enabled": False,
    "did_continuous": True,
    "did_cycle_seconds": None,
}
#: The bench ECM: RAM in 0xFB alone, DIDs in 0xC0 alone.
BENCH = {"memory_session": 0xFB}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    clock = FakeClock()
    install_clock(monkeypatch, clock)
    return clock


class _Run:
    def __init__(self, clock: FakeClock, profile: CaptureProfile, **kwargs: Any) -> None:
        metrics: list[Any] = []
        self.requests, self.readings = window_run(
            clock, profile, 30.0, on_scheduler_metrics=metrics.append, **kwargs
        )
        self.services = [data[1 : 1 + data[0]] for _at, data in self.requests]
        self.status = metrics[-1].to_dict()["did_profile"]["memory_session"]

    def sent(self, prefix: bytes) -> int:
        return sum(body.startswith(prefix) for body in self.services)

    def per_channel(self) -> Counter[str]:
        return Counter(_name(r) for r in self.readings)


def _name(reading: ObdReading) -> str:
    return str(reading.pid)


def test_an_ecm_that_answers_in_the_did_session_sees_no_difference(clock: FakeClock) -> None:
    without = _Run(clock, window_profile())
    known = _Run(clock, window_profile(), memory_session=0xFB)
    assert known.services == without.services
    assert known.sent(b"\x10\xfb") == 0
    assert known.status == {"session": "0xC0", "switches": 0, "refusals": {}}


@pytest.mark.parametrize("update", [{}, CONTINUOUS], ids=["windows", "continuous"])
def test_every_channel_is_read_on_an_ecm_that_refuses_ram_there(
    clock: FakeClock, update: dict[str, Any]
) -> None:
    truck = _Run(clock, window_profile(**update)).per_channel()
    bench = _Run(clock, window_profile(**update), memory_session=0xFB, ecu=BENCH)
    got = bench.per_channel()
    assert set(got) == set(truck)
    assert {f"mem:{name}" for name in MEMORY} <= set(got)
    assert bench.status["session"] == "0xFB"
    if update:  # the session is never handed back, so every slot a switch takes is a read less
        assert all(got[name] >= 0.45 * truck[name] for name in truck), (got, truck)
        return
    # A window ends one budget slot later. At 8 requests/s that costs Mode 01 one round
    # of five, and the window's own channels nothing.
    assert {n: got[n] for n in got if n not in MODE01} == {
        n: truck[n] for n in truck if n not in MODE01
    }
    assert all(got[name] >= 0.75 * truck[name] for name in MODE01), (got, truck)


def test_an_ecm_that_always_refuses_is_asked_again_only_now_and_then(clock: FakeClock) -> None:
    run = _Run(clock, window_profile(), memory_session=0xFB, ecu=BENCH)
    session, refused = 0x81, []
    for at, body in zip((at for at, _ in run.requests), run.services, strict=True):
        if body[0] == 0x10:
            session = body[1]
        elif body[0] == 0x23:
            if session != 0xFB:
                refused.append(at)
        elif body[0] == 0x22:
            assert session == 0xC0
    waits = [b - a for a, b in zip(refused, refused[1:], strict=False)]
    assert min(waits) >= RETRY_SECONDS
    assert max(waits) <= RETRY_SECONDS + CYCLE_S  # the next window after it is due


@pytest.mark.parametrize("update", [{}, CONTINUOUS], ids=["windows", "continuous"])
def test_a_refusal_that_clears_ends_the_switches(clock: FakeClock, update: dict[str, Any]) -> None:
    """The truck's ECM refused in 0xC0 just after it started, and the switches stayed on."""
    clears = clock.monotonic() + 8.0
    run = _Run(
        clock,
        window_profile(**update),
        memory_session=0xFB,
        ecu={**BENCH, "memory_refused_until": clears},
    )
    assert run.status["session"] == "0xC0"
    settled = clears + RETRY_SECONDS + 2
    after = [b for (at, _), b in zip(run.requests, run.services, strict=True) if at > settled]
    assert any(body[0] == 0x23 for body in after)
    assert b"\x10\xfb" not in after
    assert run.sent(b"\x10\xfb") > 0


def test_without_a_memory_session_nothing_is_tried(clock: FakeClock) -> None:
    run = _Run(clock, window_profile(), ecu=BENCH)
    assert not any(name.startswith("mem:") for name in run.per_channel())
    assert {body[1] for body in run.services if body[0] == 0x10} == {0xC0, 0x81}


def test_a_refused_memory_session_leaves_the_dids_running(clock: FakeClock) -> None:
    refuse: list[SessionReply] = [0x12] * 1000
    run = _Run(
        clock,
        window_profile(),
        memory_session=0xFB,
        ecu={**BENCH, "session_script": {0xFB: refuse}},
    )
    dids = _Run(clock, window_profile(memory=())).per_channel()
    got = run.per_channel()
    assert all(got[name] >= dids[name] - 1 for name in dids if "ECM" in name)
    (refusal,) = run.status["refusals"]
    assert refusal.startswith("0xFB: 0x12 ")


# -- the object alone -------------------------------------------------------

RAM = PollRequest(kind="memory", service=0x23, identifier=0, request_id=0x7E0, channel="mem:X")
DID = PollRequest(kind="did", service=0x22, identifier=0x1101, request_id=0x7E0, channel="X")
ANSWER = QueryResult(response=ObdResponse(0x23, None, b"\x01", 0x7E8))
REFUSED = QueryResult(negative_response_code=0x22)
SILENT = QueryResult()
LOST = QueryResult(interrupted=True)


class _Ecm:
    def __init__(self) -> None:
        self.entered: list[int] = []
        self.replies: dict[int, SessionControlResult] = {}
        self.session = WindowSession(0xC0, 0xFB, self._enter)

    def _enter(self, session: int) -> SessionControlResult:
        self.entered.append(session)
        return self.replies.get(session, SessionControlResult(ok=True))

    def needs_switch(self) -> _Ecm:
        """Learn it the way the poller does: refused in 0xC0, answered in 0xFB."""
        self.ask(RAM, REFUSED, ANSWER)
        self.ask(DID, ANSWER)
        assert self.session.memory_needs_switch
        self.entered.clear()
        self.session.take_sent()
        return self

    def ask(self, request: PollRequest, *answers: QueryResult) -> QueryResult:
        left = list(answers)
        result = self.session.ask(request, lambda: left.pop(0))
        assert not left, "asked fewer times than expected"
        return result


def test_an_address_refused_in_both_sessions_is_the_address() -> None:
    ecm = _Ecm()
    assert ecm.ask(RAM, REFUSED, REFUSED) is REFUSED
    assert ecm.entered == [0xFB, 0xC0]
    assert not ecm.session.memory_needs_switch


@pytest.mark.parametrize("first", [ANSWER, SILENT, LOST, QueryResult(negative_response_code=0x31)])
def test_only_that_refusal_is_a_reason_to_switch(first: QueryResult) -> None:
    ecm = _Ecm()
    assert ecm.ask(RAM, first) is first
    assert ecm.entered == []


def test_a_did_refusal_is_no_reason_to_switch() -> None:
    ecm = _Ecm()
    assert ecm.ask(DID, REFUSED) is REFUSED
    assert ecm.entered == []


def test_consecutive_ram_reads_share_one_switch() -> None:
    ecm = _Ecm()
    ecm.ask(RAM, REFUSED, ANSWER)
    ecm.ask(RAM, ANSWER)
    ecm.ask(DID, ANSWER)
    ecm.ask(DID, ANSWER)
    ecm.ask(RAM, ANSWER)
    assert ecm.entered == [0xFB, 0xC0, 0xFB]
    # Three session requests, and the first read sent a second time.
    assert (ecm.session.take_sent(), ecm.session.take_sent()) == (4, 0)


def test_the_did_session_is_asked_again_and_kept_if_it_answers(clock: FakeClock) -> None:
    ecm = _Ecm().needs_switch()
    clock.now += RETRY_SECONDS
    assert ecm.ask(RAM, ANSWER) is ANSWER
    assert ecm.entered == [] and not ecm.session.memory_needs_switch
    assert ecm.session.take_sent() == 0


def test_a_retry_that_is_refused_again_still_reads_the_channel(clock: FakeClock) -> None:
    ecm = _Ecm().needs_switch()
    clock.now += RETRY_SECONDS
    assert ecm.ask(RAM, REFUSED, ANSWER) is ANSWER
    assert ecm.entered == [0xFB] and ecm.session.memory_needs_switch
    assert ecm.session.take_sent() == 2
    assert ecm.ask(RAM, ANSWER) is ANSWER  # not asked again until the next retry
    assert ecm.entered == [0xFB]


def test_a_window_of_ram_alone_leaves_the_memory_session_to_ask(clock: FakeClock) -> None:
    ecm = _Ecm().needs_switch()
    ecm.ask(RAM, ANSWER)
    clock.now += RETRY_SECONDS
    ecm.ask(RAM, ANSWER)
    assert ecm.entered == [0xFB, 0xC0] and not ecm.session.memory_needs_switch


@pytest.mark.parametrize(("answer", "asked_again"), [(SILENT, False), (LOST, True)])
def test_no_answer_to_a_retry_changes_nothing(
    clock: FakeClock, answer: QueryResult, asked_again: bool
) -> None:
    """A cut-off one is asked again at once, a silent one at the next retry."""
    ecm = _Ecm().needs_switch()
    clock.now += RETRY_SECONDS
    assert ecm.ask(RAM, answer) is answer
    assert ecm.entered == [] and ecm.session.memory_needs_switch
    ecm.ask(RAM, ANSWER)
    assert ecm.session.memory_needs_switch is not asked_again


def test_a_read_cut_off_by_another_tester_is_still_owed() -> None:
    ecm = _Ecm()
    assert ecm.ask(RAM, REFUSED, LOST).interrupted
    assert not ecm.session.memory_needs_switch
    taken = _Ecm().needs_switch()
    taken.replies[0xFB] = SessionControlResult(ok=False, interrupted=True)
    result = taken.ask(RAM)
    assert (result.sent, result.interrupted) == (False, True)


def test_a_silent_switch_may_have_happened_so_the_next_did_asks_for_its_session() -> None:
    ecm = _Ecm().needs_switch()
    ecm.replies = dict.fromkeys((0xFB, 0xC0), SessionControlResult(ok=False))
    assert ecm.ask(RAM).response is None
    assert ecm.entered == [0xFB, 0xC0]
    ecm.replies.clear()
    assert ecm.ask(DID, ANSWER) is ANSWER
    assert ecm.entered[-1] == 0xC0


def test_the_vehicle_names_its_memory_session() -> None:
    access = did_access()
    assert access is not None and access.memory_session == 0xFB
