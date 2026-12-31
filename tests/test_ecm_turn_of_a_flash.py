"""A flash's turn on the ECM (R31.5).

The flash job's own tests are left as they were when it moved to ``tx_gate.take_turn``; what
the move added is here. ``_run`` and ``_take_the_ecm`` are the real ones. The sequence between
them, which talks to the ECM, is not.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, cast

import can
import pytest

from src.collection import capture_generation, tx_gate
from src.control.ecu_flash_job import EcuFlashJob, FlashOutcome, FlashRefusedError, _Progress


@pytest.fixture(autouse=True)
def _reset_gate() -> Iterator[None]:
    tx_gate.set_passive(False, source="test")
    tx_gate.reset_ecm_session_claims()
    yield
    tx_gate.set_passive(False, source="test")
    tx_gate.reset_ecm_session_claims()


def _job(looked: list[str], sequence: Callable[..., FlashOutcome] | None = None) -> EcuFlashJob:
    """What the two methods use of the job. ``looked`` gets who had the ECM at the last look
    at the vehicle."""
    return cast(
        EcuFlashJob,
        SimpleNamespace(
            _guard=SimpleNamespace(
                check_before_entry=lambda _signals: looked.append(tx_gate.ecm_session_owner())
            ),
            _signals=None,
            _now=time.time,
            _update=lambda **_fields: None,
            _unverified_write=SimpleNamespace(at_risk=frozenset),
            _sequence=sequence,
            _forget_calibration=lambda: None,
            _emit=lambda *_event: None,
            _finish=lambda *_args, **_kw: None,
        ),
    )


def _take(progress: _Progress, looked: list[str] | None = None) -> tx_gate.Turn:
    EcuFlashJob._take_the_ecm(_job([] if looked is None else looked), progress)
    assert progress.turn is not None
    return progress.turn


def test_a_flash_waits_for_the_question_in_flight() -> None:
    """Its last look at the vehicle, and so the entry behind it, comes after the answer
    still owed."""
    looked: list[str] = []
    progress = _Progress()
    sent: list[can.Message] = []
    bus = cast(can.BusABC, SimpleNamespace(send=sent.append))
    with ThreadPoolExecutor(1) as pool:
        with tx_gate.Question(bus, "poll RPM") as question:
            taking = pool.submit(_take, progress, looked)
            until = time.monotonic() + 5.0
            while not tx_gate.snapshot()["turns_waiting"]:
                assert time.monotonic() < until, "it never asked for its turn"
                time.sleep(0.001)
            assert question.send(can.Message(arbitration_id=0x7E0, data=b"\x30"))
            assert looked == [] and progress.turn is None
        turn = taking.result(5)
    assert looked == ["ecu_flash"] and len(sent) == 1
    turn.release()
    assert tx_gate.quiet_reason() is None


def test_a_flash_is_refused_by_a_short_turn_and_does_not_wait_for_it() -> None:
    """The vehicle was checked before this, so it does not start a while later."""
    verify = tx_gate.take_turn("memory_verify", why="t", expected_seconds=1, ttl_seconds=30)
    ending = threading.Timer(0.2, verify.release)  # one that waited would get its turn
    ending.start()
    looked: list[str] = []
    with pytest.raises(FlashRefusedError, match="held by memory_verify"):
        _take(_Progress(), looked)
    assert looked == []
    ending.join()


def test_a_flash_never_loses_its_turn_to_the_clock() -> None:
    """Polling must not start under a flash that hangs."""
    turn = _take(_Progress())
    assert not tx_gate.check_expiry(now=time.monotonic() + 1e9)
    assert turn.problem() is None


def test_the_ecm_is_kept_for_a_repair_before_the_flash_lets_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In between, polling would talk to a kernel holding half a calibration."""

    def sequence(*args: Any, **_kw: Any) -> FlashOutcome:
        progress: _Progress = args[-1]
        _take(progress)
        progress.at_risk = progress.entry_started = True
        return FlashOutcome(False, "a sector did not verify")

    owners: list[str] = []
    monkeypatch.setattr(capture_generation, "bump", owners.append)
    job = _job([], sequence)
    EcuFlashJob._run(job, "sha", "sha", "ecu", "edit", "", None, "", False)  # type: ignore[arg-type]
    assert owners == ["ecm-session-ecu_flash", "ecm-session-ecu_repair"]
    assert tx_gate.ecm_session_owner() == "ecu_repair"
