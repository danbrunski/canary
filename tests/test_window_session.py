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
from src.collection.window_session import WindowSession
from src.decode.dids import did_access
from src.validation.scripted_ecu import SessionReply
from tests.capture_builders import MEMORY, MODE01, window_profile, window_run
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


def test_the_did_session_is_asked_only_until_it_has_refused_once(clock: FakeClock) -> None:
    run = _Run(clock, window_profile(), memory_session=0xFB, ecu=BENCH)
    session, refused = 0x81, 0
    for body in run.services:
        if body[0] == 0x10:
            session = body[1]
        elif body[0] == 0x23:
            refused += session != 0xFB
        elif body[0] == 0x22:
            assert session == 0xC0
    assert refused == 1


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
    def __init__(self, **sessions: SessionControlResult) -> None:
        self.entered: list[int] = []
        self.replies = {int(k[1:], 16): v for k, v in sessions.items()}
        self.session = WindowSession(0xC0, 0xFB, self._enter)

    def _enter(self, session: int) -> SessionControlResult:
        self.entered.append(session)
        return self.replies.get(session, SessionControlResult(ok=True))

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
    assert (ecm.session.take_sent(), ecm.session.take_sent()) == (3, 0)


def test_a_read_cut_off_by_another_tester_is_still_owed() -> None:
    ecm = _Ecm()
    assert ecm.ask(RAM, REFUSED, LOST).interrupted
    assert not ecm.session.memory_needs_switch
    taken = _Ecm(xFB=SessionControlResult(ok=False, interrupted=True))
    taken.session.memory_needs_switch = True
    result = taken.ask(RAM)
    assert (result.sent, result.interrupted) == (False, True)


def test_a_silent_switch_may_have_happened_so_the_next_did_asks_for_its_session() -> None:
    ecm = _Ecm(xFB=SessionControlResult(ok=False), xC0=SessionControlResult(ok=False))
    ecm.session.memory_needs_switch = True
    assert ecm.ask(RAM).response is None
    assert ecm.entered == [0xFB, 0xC0]
    ecm.replies.clear()
    assert ecm.ask(DID, ANSWER) is ANSWER
    assert ecm.entered[-1] == 0xC0


def test_the_vehicle_names_its_memory_session() -> None:
    access = did_access()
    assert access is not None and access.memory_session == 0xFB
