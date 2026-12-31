"""One owner for the CAN side of the ECM (R31): turns and questions in ``tx_gate``."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast, get_args

import can
import pytest

from src.collection import capture_generation, capture_lifetime, tx_gate
from src.collection.calibration_id import CalibrationIdSpec
from src.collection.can_obd_client import CanObdClient
from src.collection.can_obd_loop import run_can_obd_loop
from src.collection.obd_scheduler import CanObdSpec
from src.config import CanBusConfig
from src.control.key_cycle_pairing import HELD, key_evidence
from src.vehicle_state import derive_from_inputs

SHORT = tuple(h for h, rule in tx_gate.HOLDERS.items() if rule.kind == "short")
LONG = tuple(h for h, rule in tx_gate.HOLDERS.items() if rule.kind == "long")


@pytest.fixture(autouse=True)
def _reset_gate() -> Iterator[None]:
    tx_gate.set_passive(False, source="test")
    tx_gate.reset_ecm_session_claims()
    yield
    tx_gate.set_passive(False, source="test")
    tx_gate.reset_ecm_session_claims()


@pytest.fixture
def pool() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor(4) as threads:
        yield threads


class _Bus:
    """Records what is sent. ``answer`` makes the replies to one request, after ``delay``."""

    def __init__(
        self,
        answer: Callable[[bytes], list[bytes]] = lambda _request: [],
        *,
        delay: float = 0.0,
    ) -> None:
        self.sent: list[bytes] = []
        self.on_send: Callable[[], None] = lambda: None
        self._answer = answer
        self._delay = delay
        self._due: list[tuple[float, bytes]] = []

    def send(self, message: can.Message, timeout: float | None = None) -> None:
        request = bytes(message.data)
        self.sent.append(request)
        at = time.monotonic() + self._delay
        self._due.extend((at, reply) for reply in self._answer(request))
        self.on_send()

    def recv(self, timeout: float | None = None) -> can.Message | None:
        until = time.monotonic() + (timeout or 0.0)
        while True:
            now = time.monotonic()
            if self._due and self._due[0][0] <= now:
                data = self._due.pop(0)[1]
                return can.Message(
                    arbitration_id=0x7E8, data=data, is_extended_id=False, timestamp=time.time()
                )
            if now >= until:
                return None
            time.sleep(min(0.001, until - now))

    def shutdown(self) -> None:  # pragma: no cover - interface completeness
        pass


def _bus(bus: _Bus) -> can.BusABC:
    return cast(can.BusABC, bus)


def _msg() -> can.Message:
    return can.Message(arbitration_id=0x7E0, data=b"\x02\x01\x0c", is_extended_id=False)


def _take(holder: Any = "ram_tables", **options: Any) -> tx_gate.Turn:
    settings: dict[str, Any] = {
        "why": "a test",
        "expected_seconds": 0.5,
        "ttl_seconds": 30.0,
        "wait_seconds": 5.0,
    }
    return tx_gate.take_turn(holder, **(settings | options))


def _wait_for(condition: Callable[[], object]) -> None:
    until = time.monotonic() + 5.0
    while not condition():
        assert time.monotonic() < until, "never happened"
        time.sleep(0.001)


def _in_line() -> int:
    return len(tx_gate.snapshot()["turns_waiting"])


# -- R31.1: one question at a time, and never a turn in the middle of one ---------------


def test_a_turn_waits_for_the_question_in_flight(pool: ThreadPoolExecutor) -> None:
    bus = _Bus()
    with tx_gate.Question(_bus(bus), "poll RPM") as question:
        assert question.send(_msg())
        turn = pool.submit(_take)
        _wait_for(_in_line)
        assert not turn.done()
        # Nothing new starts, and the question in flight may still finish (flow control).
        assert tx_gate.quiet_reason() == "short_turn"
        with tx_gate.Question(_bus(bus), "poll SPEED") as late:
            assert not late.send(_msg())
        assert question.send(_msg())
        assert not question.interrupted
    turn.result(5).release()
    assert len(bus.sent) == 2
    assert tx_gate.quiet_reason() is None


def test_a_question_that_never_ends_refuses_the_turn_and_is_named() -> None:
    with (
        tx_gate.Question(_bus(_Bus()), "poll RPM"),
        pytest.raises(tx_gate.EcmBusyError, match=r"in flight \(poll RPM\)"),
    ):
        _take(wait_seconds=0.05)
    assert tx_gate.quiet_reason() is None


def test_only_questions_asked_in_the_turn_go_out() -> None:
    bus = _Bus()
    with _take() as turn:
        with tx_gate.Question(_bus(bus), "poll RPM") as poll:
            assert not poll.send(_msg())
        with tx_gate.Question(_bus(bus), "a table", turn=turn) as mine:
            assert mine.send(_msg())
    with tx_gate.Question(_bus(bus), "after it", turn=turn) as late:
        assert not late.send(_msg())
    assert len(bus.sent) == 1


def test_a_question_that_was_not_opened_or_has_ended_sends_nothing() -> None:
    bus = _Bus()
    question = tx_gate.Question(_bus(bus), "poll RPM")
    assert not question.send(_msg())
    with question:
        pass
    assert not question.send(_msg())
    assert bus.sent == []


def test_a_tester_that_joins_the_turn_silences_it() -> None:
    bus = _Bus()
    with _take() as turn:
        with tx_gate.Question(_bus(bus), "a table", turn=turn) as question:
            tx_gate.claim_ecm_session("foreign", ttl_seconds=10.0)
            assert not question.send(_msg())
            assert question.interrupted
        assert "went to foreign" in (turn.problem() or "")
    assert bus.sent == []


@pytest.mark.parametrize("in_a_turn", [False, True])
def test_nothing_more_of_a_question_goes_out_once_passive_is_armed(in_a_turn: bool) -> None:
    """The ECM's first frame asks for flow control. Whoever armed passive has the bus by then."""
    armed: list[bool] = []

    def answer(_request: bytes) -> list[bytes]:
        if armed:
            return []
        armed.append(tx_gate.set_passive(True, source="control"))
        return [bytes.fromhex("1014490201414243")]

    bus = _Bus(answer)
    turn = _take() if in_a_turn else None
    client = CanObdClient(_bus(bus), timeout_seconds=0.05, turn=turn)
    assert client.query_or_nrc(service=0x09, identifier=0x02) == (None, None)
    assert armed and len(bus.sent) == 1


def test_a_lapsed_turn_cannot_be_had_back_nor_end_the_next_one() -> None:
    lapsed = _take(ttl_seconds=5.0)
    assert tx_gate.check_expiry(now=time.monotonic() + 6.0)
    assert "lapsed" in (lapsed.problem() or "")
    with pytest.raises(tx_gate.TurnLapsedError):
        lapsed.renew()
    with _take() as current:
        lapsed.release()
        assert current.problem() is None


def test_renewing_pushes_the_expiry_out() -> None:
    with _take(ttl_seconds=5.0) as turn:
        time.sleep(0.01)
        before = tx_gate._claims["ram_tables"].until
        turn.renew()
        after = tx_gate._claims["ram_tables"].until
        assert before is not None and after is not None and after > before


def test_a_turn_renewed_while_expiry_is_looking_is_not_ended(
    monkeypatch: pytest.MonkeyPatch, pool: ThreadPoolExecutor
) -> None:
    """Expiry found it, let go of the lock, and ended it by name after the renewal."""
    renewed: list[Any] = []

    def looking(*_said: Any, **_extra: Any) -> None:
        if not renewed:
            renewed.append(pool.submit(turn.renew))
            time.sleep(0.05)  # it has every chance to renew first

    turn = _take(ttl_seconds=5.0)
    monkeypatch.setattr(tx_gate.log, "warning", looking)
    tx_gate.check_expiry(now=time.monotonic() + 6.0)
    monkeypatch.undo()
    # Whichever came first, the holder is told the truth.
    if renewed[0].exception(5) is None:
        assert turn.problem() is None
    else:
        assert "lapsed" in (turn.problem() or "")


def test_a_passive_switch_that_expires_ends_its_pause() -> None:
    """Its pause stayed open in the capture ledger for the rest of the capture."""
    capture_lifetime._reset_for_tests()
    capture_lifetime.begin(time.monotonic(), profile="t", generation=0)
    now = time.monotonic()
    tx_gate.set_passive(True, source="control", ttl_seconds=5.0, now=now)
    assert tx_gate.check_expiry(now=now + 6.0)
    ledger = capture_lifetime.snapshot(now + 10.0)
    capture_lifetime._reset_for_tests()
    assert ledger is not None
    (window,) = ledger.pause_windows
    assert window.end_s is not None


# -- R31.2: short turns queue, long ones refuse -------------------------------------------


def test_every_holder_has_a_rule_and_only_turn_holders_take_turns() -> None:
    def names(alias: Any) -> set[str]:
        return {n for part in get_args(alias) for n in (get_args(part) or (part,))}

    assert set(tx_gate.HOLDERS) == names(tx_gate.EcmSessionHolder)
    assert {*SHORT, *LONG} == set(get_args(tx_gate.TurnHolder))
    assert next(iter(tx_gate.HOLDERS)) == "foreign"


def test_short_turns_queue_first_come_first_served(pool: ThreadPoolExecutor) -> None:
    order: list[str] = []

    def conversation(holder: str) -> None:
        with _take(holder):
            order.append(holder)
            assert tx_gate.ecm_session_owner() == holder

    with _take("ram_tables"):
        waiting = [pool.submit(conversation, "memory_verify")]
        _wait_for(lambda: _in_line() == 1)
        waiting.append(pool.submit(conversation, "format_read"))
        _wait_for(lambda: _in_line() == 2)
        assert order == []
    for future in waiting:
        future.result(5)
    assert order == ["memory_verify", "format_read"]
    assert tx_gate.snapshot()["ecm_session_claims"] == {}


def test_who_comes_later_does_not_overtake_the_line(pool: ThreadPoolExecutor) -> None:
    """The one who lets go asks again at once, before the one in line has woken up."""
    order: list[str] = []

    def conversation() -> None:
        with _take("memory_verify"):
            order.append("first in line")

    for _ in range(20):
        holding = _take("ram_tables")
        waiting = pool.submit(conversation)
        _wait_for(_in_line)
        holding.release()
        with _take("ram_tables"):
            order.append("came later")
        waiting.result(5)
    assert order == ["first in line", "came later"] * 20


def test_the_ledger_hears_of_turns_in_order(
    pool: ThreadPoolExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next turn's pause was recorded before the last one's resume, so the capture
    looked live while the ECM was held."""
    record = tx_gate._owner_changed

    def slow(previous: Any, current: Any, now: float) -> None:
        if current == "can_diagnostics":
            time.sleep(0.05)
        record(previous, current, now)

    capture_lifetime._reset_for_tests()
    capture_lifetime.begin(time.monotonic(), profile="t", generation=0)
    monkeypatch.setattr(tx_gate, "_owner_changed", slow)
    first = _take()
    second = pool.submit(_take)
    _wait_for(_in_line)
    first.release()
    second.result(5)
    ledger = capture_lifetime.snapshot(time.monotonic())
    second.result(5).release()
    capture_lifetime._reset_for_tests()
    assert ledger is not None
    assert [window.end_s is None for window in ledger.pause_windows] == [False, True]


def test_waiting_for_polling_does_not_stop_it(pool: ThreadPoolExecutor) -> None:
    assert tx_gate.wait_for_polling(0) is None
    turn = _take("memory_verify")
    waiting = pool.submit(tx_gate.wait_for_polling, 5.0)
    assert "held by memory_verify" in (tx_gate.wait_for_polling(0.02) or "")
    assert _in_line() == 0 and not waiting.done()
    turn.release()
    assert waiting.result(5) is None


@pytest.mark.parametrize("holder", LONG)
def test_nobody_waits_for_polling_behind_a_long_turn(holder: Any) -> None:
    with _take(holder):
        started = time.monotonic()
        assert f"held by {holder}" in (tx_gate.wait_for_polling(5.0) or "")
        assert time.monotonic() - started < 1.0
    tx_gate.set_passive(True, source="control")
    assert "passive mode is armed" in (tx_gate.wait_for_polling(5.0) or "")


@pytest.mark.parametrize("holder", LONG)
def test_a_long_turn_refuses_at_once_with_who_and_since_when(holder: Any) -> None:
    with _take(holder, ttl_seconds=None):
        started = time.monotonic()
        with pytest.raises(tx_gate.EcmBusyError) as refused:
            _take()
        assert time.monotonic() - started < 1.0
    said = str(refused.value)
    assert f"held by {holder}" in said and tx_gate.HOLDERS[holder].words in said
    assert " since " in said and "UTC" in said


def test_a_long_turn_that_is_still_waiting_refuses_who_comes_after(
    pool: ThreadPoolExecutor,
) -> None:
    with tx_gate.Question(_bus(_Bus()), "poll RPM"):
        backup = pool.submit(_take, "rom_backup")
        _wait_for(_in_line)
        with pytest.raises(tx_gate.EcmBusyError, match="the ECU backup .* about to take it"):
            _take()
    backup.result(5).release()


def test_a_caller_that_will_not_queue_is_refused_by_a_short_turn() -> None:
    with _take("ram_tables"), pytest.raises(tx_gate.EcmBusyError, match="held by ram_tables"):
        _take("ecu_flash", queue=False)


@pytest.mark.parametrize("holder", ["foreign", "kline"])
def test_a_tester_on_the_wire_refuses_and_ends_a_wait(
    holder: Any, pool: ThreadPoolExecutor
) -> None:
    with _take("ram_tables"):
        waiting = pool.submit(_take, "memory_verify")
        _wait_for(_in_line)
        tx_gate.claim_ecm_session(holder)
        with pytest.raises(tx_gate.EcmBusyError, match=f"held by {holder}"):
            waiting.result(5)
    with pytest.raises(tx_gate.EcmBusyError, match=f"held by {holder}"):
        _take()


def test_the_passive_switch_refuses_and_ends_a_wait(pool: ThreadPoolExecutor) -> None:
    with _take("ram_tables"):
        waiting = pool.submit(_take, "memory_verify")
        _wait_for(_in_line)
        tx_gate.set_passive(True, source="control")
        with pytest.raises(tx_gate.EcmBusyError, match="passive mode is armed"):
            waiting.result(5)
    with pytest.raises(tx_gate.EcmBusyError, match="passive mode is armed"):
        _take()


def test_only_the_repair_flash_goes_beside_a_kept_ecm() -> None:
    tx_gate.keep_for_repair()
    with pytest.raises(tx_gate.EcmBusyError, match="held by ecu_repair"):
        _take("ram_tables")
    with _take("ecu_flash", queue=False):
        pass
    assert tx_gate.claim_held("ecu_repair")
    tx_gate.end_repair()
    assert tx_gate.quiet_reason() is None


# -- R31.3: whose turn it is ---------------------------------------------------------------


def _hold(holder: str) -> None:
    if holder in (*SHORT, *LONG):
        _take(holder)
    elif holder == "ecu_repair":
        tx_gate.keep_for_repair()
    else:
        tx_gate.claim_ecm_session(cast(tx_gate.WireHolder, holder))


@pytest.mark.parametrize("holder", list(tx_gate.HOLDERS))
def test_status_vehicle_state_and_pairing_say_whose_turn_it_is(holder: str) -> None:
    from datetime import UTC, datetime

    _hold(holder)
    expected = (
        "other_tester" if holder == "foreign" else "short_turn" if holder in SHORT else "long_turn"
    )
    assert tx_gate.is_passive()
    status = tx_gate.snapshot()
    assert status["quiet_reason"] == expected and status["tx_suppressed"] is True
    assert status["enabled"] is False
    assert status["turn"]["holder"] == holder
    assert status["turn"]["kind"] == tx_gate.HOLDERS[holder].kind  # type: ignore[index]
    assert status["turn"]["why"] and status["turn"]["since"]

    vehicle = derive_from_inputs({"can_freshness_seconds": 0.1}, None, datetime.now(UTC))
    assert (vehicle.state, vehicle.passive) == ("passive", True)
    assert vehicle.to_dict()["quiet_reason"] == expected
    assert key_evidence(vehicle) == (HELD if holder in SHORT else "passive")


def test_the_operators_switch_outranks_every_other_reason() -> None:
    from datetime import UTC, datetime

    _take("ram_tables")
    tx_gate.set_passive(True, source="control")
    assert tx_gate.quiet_reason() == "passive_switch"
    vehicle = derive_from_inputs({"can_freshness_seconds": 0.1}, None, datetime.now(UTC))
    assert key_evidence(vehicle) == "passive"


def test_nothing_is_quiet_while_canary_polls() -> None:
    from datetime import UTC, datetime

    status = tx_gate.snapshot()
    assert status["quiet_reason"] is None and status["turn"] is None
    vehicle = derive_from_inputs(
        {"rpm": 0.0, "obd_freshness_seconds": 0.1, "can_freshness_seconds": 0.1},
        None,
        datetime.now(UTC),
    )
    assert vehicle.quiet_reason is None and key_evidence(vehicle) == "ignition_only"


# -- R31.4: polling resumes where it stopped -----------------------------------------------


def _ecu(request: bytes) -> list[bytes]:
    """Mode 01 RPM and SPEED, asked one at a time."""
    values = {0x0C: b"\x0c\x80", 0x0D: b"\x32"}
    if request[1] != 0x01 or request[2] not in values:
        return []
    body = bytes([0x41, request[2]]) + values[request[2]]
    return [(bytes([len(body)]) + body).ljust(8, b"\x00")]


def _poll(
    bus: _Bus,
    seconds: float,
    readings: list[Any],
    *,
    stop: threading.Event | None = None,
    **spec: Any,
) -> dict[str, dict[str, Any]]:
    """Poll for ``seconds``, or until ``stop``."""
    metrics: list[Any] = []
    settings: dict[str, Any] = {
        "pids": ("RPM", "SPEED"),
        "batch_max_pids": 1,
        "request_timeout_seconds": 0.1,
        "dtc_poll_interval_seconds": 0.0,
        "service_poll_interval_seconds": 0.0,
    }
    run_can_obd_loop(
        _bus(bus),
        CanObdSpec(
            can=CanBusConfig(interface="virtual", channel="test", bitrate=500000),
            poll_rate_hz=20.0,
            **(settings | spec),
        ),
        on_frame=lambda _msg: None,
        on_reading=readings.append,
        stop_event=stop or threading.Event(),
        deadline_monotonic=time.monotonic() + seconds,
        on_scheduler_metrics=metrics.append,
        scheduler_metrics_interval_seconds=0.05,
    )
    # Not the last snapshot: the run's own end cuts off the last question.
    return {
        request["channel"]: request
        for request in metrics[-2:][0].to_dict()["requests"]
        if request["channel"] in ("RPM", "SPEED")
    }


def test_a_turn_taken_while_polling_loses_no_question(pool: ThreadPoolExecutor) -> None:
    bus = _Bus(_ecu, delay=0.02)
    readings: list[Any] = []
    # Long enough that a busy host does not miss an answer by itself.
    polling = pool.submit(_poll, bus, 1.5, readings, request_timeout_seconds=0.5)
    _wait_for(lambda: len(readings) > 3)
    for _ in range(8):
        with _take():
            assert bus._due == [], "every answer was heard before the turn began"
            asked = len(bus.sent)
            time.sleep(0.03)
            assert len(bus.sent) == asked
        time.sleep(0.03)
    after = len(readings)
    latest = polling.result(10)
    assert len(readings) > after, "polling resumed"
    assert not any(request["backed_off"] for request in latest.values())


def _tester(seconds: float) -> None:
    """Another tester takes the ECM for ``seconds``."""
    tx_gate.claim_ecm_session("foreign")
    threading.Timer(seconds, tx_gate.release_ecm_session, ["foreign"]).start()


def _passive(seconds: float) -> None:
    """The operator arms passive mode for ``seconds``."""
    tx_gate.set_passive(True, source="test")
    threading.Timer(seconds, tx_gate.set_passive, [False]).start()


@pytest.mark.parametrize("cut_off", [_tester, _passive])
def test_a_question_that_was_cut_off_backs_nothing_off(cut_off: Callable[[float], None]) -> None:
    """It lands after the request, so the answer never comes. The capture generation is put
    back, so nothing can be inferred from it."""
    cut: list[int] = []
    enough = threading.Event()

    def answer(request: bytes) -> list[bytes]:
        if not cut and len(readings) >= 6 and request[2] == 0x0D:
            cut.append(len(bus.sent))
            generation = capture_generation._generation
            cut_off(0.3)
            capture_generation._generation = generation
            return []
        if cut and len(bus.sent) >= cut[0] + 10:
            enough.set()
        return _ecu(request)

    readings: list[Any] = []
    bus = _Bus(answer)
    speed = _poll(bus, 5.0, readings, stop=enough)["SPEED"]
    assert len(cut) == 1
    assert speed["timeouts"] == 1  # the ledger still adds up
    assert not speed["backed_off"]
    # Asked again as soon as the ECM is free.
    assert 0x0D in [request[2] for request in bus.sent[cut[0] : cut[0] + 3]]


def test_batches_that_were_cut_off_do_not_end_batching() -> None:
    """Three unanswered batches in a row end it for good."""

    def ecu(request: bytes) -> list[bytes]:
        pids = request[2 : 1 + request[0]]
        if request[1] != 0x01 or not set(pids) <= {0x0C, 0x0D}:
            return []
        values = {0x0C: b"\x0c\x80", 0x0D: b"\x32"}
        body = b"\x41" + b"".join(bytes([pid]) + values[pid] for pid in pids)
        return [(bytes([len(body)]) + body).ljust(8, b"\x00")]

    cuts: list[int] = []
    enough = threading.Event()

    def answer(request: bytes) -> list[bytes]:
        if len(cuts) < 6 and len(readings) > 6 and request[:2] == b"\x03\x01":
            cuts.append(len(bus.sent))
            _tester(0.02)
            return []
        if len(cuts) == 6 and len(bus.sent) >= cuts[-1] + 10:
            enough.set()
        return ecu(request)

    readings: list[Any] = []
    bus = _Bus(answer)
    latest = _poll(bus, 5.0, readings, stop=enough, batch_max_pids=6)
    assert len(cuts) == 6
    after = [request for request in bus.sent[cuts[-1] :] if request[2] in (0x0C, 0x0D)]
    assert after and all(request[0] == 3 for request in after), "still asked in one batch"
    assert not any(request["backed_off"] for request in latest.values())


def test_a_support_question_that_was_cut_off_is_asked_again() -> None:
    cut: list[bytes] = []

    def answer(request: bytes) -> list[bytes]:
        if not cut:
            cut.append(request)
            _tester(0.05)
        elif request == cut[0]:
            again.set()
        return []

    again = threading.Event()
    bus = _Bus(answer)
    _poll(bus, 5.0, [], stop=again, pids=("auto",))
    assert cut[0][1:3] == b"\x01\x00", "the walk starts with support group 0x00"
    assert again.is_set()


def test_an_identification_read_that_was_cut_off_is_asked_again() -> None:
    asked: list[bytes] = []

    def answer(request: bytes) -> list[bytes]:
        if request[1] == 0x21:
            asked.append(request)
            if len(asked) == 1:
                _tester(0.05)
            else:
                again.set()
            return []
        return _ecu(request)

    again = threading.Event()
    spec = CalibrationIdSpec(
        local_identifier=0x10, request_id=0x7E0, needs_session=False, retry_seconds=60.0
    )
    _poll(_Bus(answer), 5.0, [], stop=again, calibration_id=spec)
    assert again.is_set()  # an ECM that kept silent is asked again after a minute


def test_a_question_that_was_not_let_out_is_not_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tester joins between the loop's own check and the question."""
    enter = tx_gate.Question.__enter__
    held: list[int] = []

    def entering(question: tx_gate.Question) -> tx_gate.Question:
        if not held and len(readings) >= 6 and question.what == "poll SPEED":
            held.append(len(bus.sent))
            _tester(0.05)
        return enter(question)

    monkeypatch.setattr(tx_gate.Question, "__enter__", entering)
    readings: list[Any] = []
    bus = _Bus(_ecu)
    speed = _poll(bus, 1.0, readings)["SPEED"]
    assert len(held) == 1
    assert speed["timeouts"] == 0 and not speed["backed_off"]
    assert 0x0D in [request[2] for request in bus.sent[held[0] : held[0] + 2]]


def test_a_channel_the_ecm_ignores_is_still_backed_off() -> None:
    bus = _Bus(lambda request: _ecu(request) if request[2] == 0x0C else [])
    latest = _poll(bus, 0.8, [])
    assert latest["SPEED"]["backed_off"] and not latest["RPM"]["backed_off"]


def test_a_probe_a_tester_cut_off_is_not_the_channels_answer() -> None:
    def answer(_request: bytes) -> list[bytes]:
        tx_gate.claim_ecm_session("foreign", ttl_seconds=5.0)
        return []

    client = CanObdClient(_bus(_Bus(answer)), timeout_seconds=0.02)
    assert client.probe_support(0x01, 0x00).interrupted
    tx_gate.reset_ecm_session_claims()
    silent = CanObdClient(_bus(_Bus()), timeout_seconds=0.02)
    assert not silent.probe_support(0x01, 0x00).interrupted
