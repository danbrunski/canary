"""R23.3: the profile gate keeps one view per state, so no verdict may outlive it.

``tuning_profile.view()`` hands out the same :class:`ProfileView`, with its
upper-cased selection sets, until the profile, the alias table or the pause
flag is replaced. These drive the real loop one tick at a time and read what
that tick's eligibility filter admits.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator

import pytest

from src.collection import can_obd_loop, tuning_profile
from src.collection import discovery as discovery_registry
from src.collection.capture_profiles import CaptureProfile
from src.collection.obd_scheduler import CanObdSpec, _count_active_requests
from src.config import CanBusConfig
from tests.capture_round_fakes import FakeClock, ScriptedEcu, install_clock, support_bits

#: Mode 06: group 0x00 claims MID 0x01 and stops.
MODE06_SUPPORT = {0x00: support_bits(0x01, base=0x00)}
MODE06_VALUES = {0x01: bytes([0x01, 0x0C, 0x24, 0x00, 0x03, 0x00, 0x00, 0x00, 0xFF])}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    install_clock(monkeypatch, fake)
    return fake


@pytest.fixture
def admitted(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[set[str]]]:
    """The channels each issuing tick's eligibility filter let through."""
    seen: list[set[str]] = []

    def spy(requests, states, now, *, eligible=None):
        seen.append(
            {r.channel for i, r in enumerate(requests) if eligible is None or eligible(i, r)}
        )
        return _count_active_requests(requests, states, now, eligible=eligible)

    monkeypatch.setattr(can_obd_loop, "_count_active_requests", spy)
    yield seen
    discovery_registry.reset_discovery()


def _profile(name: str, *channels: str) -> CaptureProfile:
    return CaptureProfile(
        name=name,
        mode01=dict.fromkeys(channels, 1.0),
        corpus_eligible=False,
        storage_prefix="_capture-gate",
    )


def _loop(bus: ScriptedEcu, **spec_overrides: object) -> can_obd_loop._CanObdLoop:
    spec: dict[str, object] = {
        "can": CanBusConfig(interface="virtual", channel="gate", bitrate=500000),
        "poll_rate_hz": 4.0,
        "pids": ("RPM", "SPEED"),
        "batch_max_pids": 1,
        "priority_channels": (),
        "dtc_poll_interval_seconds": 0.0,
        "service_poll_interval_seconds": 0.0,
        "request_timeout_seconds": 0.2,
        "capture_profiles_enabled": True,
    }
    spec.update(spec_overrides)
    return can_obd_loop._CanObdLoop(
        bus,  # type: ignore[arg-type]
        CanObdSpec(**spec),  # type: ignore[arg-type]
        on_frame=lambda _msg: None,
        on_reading=lambda _reading: None,
        stop_event=threading.Event(),
        deadline_monotonic=None,
        client_factory=None,
        on_scheduler_metrics=None,
        scheduler_metrics_interval_seconds=5.0,
    )


def _requested_pids(bus: ScriptedEcu, since: int) -> set[int]:
    return {msg.data[2] for _at, msg in bus.sent[since:] if msg.data[1] == 0x01}


def _tick_for(loop: can_obd_loop._CanObdLoop, clock: FakeClock, seconds: float) -> None:
    end = clock.monotonic() + seconds
    while clock.monotonic() < end:
        loop._tick()


def test_profile_change_pause_and_resume_are_seen_on_the_next_tick(
    clock: FakeClock, admitted: list[set[str]]
) -> None:
    tuning_profile.activate(_profile("only-rpm", "RPM"), source="test")
    bus = ScriptedEcu(clock)
    loop = _loop(bus)
    _tick_for(loop, clock, 1.0)
    assert admitted and all(channels == {"RPM"} for channels in admitted)
    assert _requested_pids(bus, 0) == {0x0C}

    def next_tick() -> set[str]:
        before = len(admitted)
        loop._tick()
        assert len(admitted) == before + 1
        return admitted[-1]

    sent = len(bus.sent)
    tuning_profile.activate(_profile("only-speed", "SPEED"), source="test")
    assert next_tick() == {"SPEED"}
    _tick_for(loop, clock, 1.0)
    assert _requested_pids(bus, sent) == {0x0D}

    tuning_profile.set_paused(True)
    assert next_tick() == set()
    sent = len(bus.sent)
    _tick_for(loop, clock, 1.0)
    assert _requested_pids(bus, sent) == set()

    tuning_profile.set_paused(False)
    assert next_tick() == {"SPEED"}
    _tick_for(loop, clock, 1.0)
    assert _requested_pids(bus, sent) == {0x0D}


@pytest.mark.parametrize("selected", [True, False])
def test_a_request_appended_by_discovery_is_gated_on_the_next_tick(
    clock: FakeClock, admitted: list[set[str]], selected: bool
) -> None:
    channels = ("RPM", "MONITOR_RESULTS") if selected else ("RPM",)
    tuning_profile.activate(_profile("monitors", *channels), source="test")
    bus = ScriptedEcu(clock, mode06_support=MODE06_SUPPORT, mode06_values=MODE06_VALUES)
    loop = _loop(bus, service_poll_interval_seconds=300.0, service_mids="auto")
    planned = len(loop.requests)
    for _ in range(200):
        loop._tick()
        if len(loop.requests) > planned:
            break
    assert [r.channel for r in loop.requests[planned:]] == ["MONITOR_RESULTS"]
    # The gate has answered for this plan's state many times over by now.
    assert admitted and all("MONITOR_RESULTS" not in seen for seen in admitted)

    before = len(admitted)
    loop._tick()
    assert len(admitted) == before + 1
    assert admitted[-1] == set(channels)
    verdict = can_obd_loop._loop_request_verdict(None, True, set(), planned, loop.requests[planned])
    assert verdict.reason == ("ok" if selected else "not_selected")
    _tick_for(loop, clock, 2.0)
    reads = [msg for _at, msg in bus.sent if bytes(msg.data[1:3]) == b"\x06\x01"]
    assert bool(reads) is selected


def test_one_view_serves_until_the_state_it_was_built_from_is_replaced() -> None:
    profile = CaptureProfile(
        name="dids",
        mode01={"RPM": 1.0},
        mode22=("ECM_RPM",),
        corpus_eligible=False,
        storage_prefix="_capture-gate",
    )
    tuning_profile.activate(profile, source="test")
    first = tuning_profile.view()
    assert tuning_profile.view() is first
    assert first._selected_dids == {"ECM_RPM"}

    tuning_profile.configure_did_aliases({"ECM_RPM": "DID_1101"})
    aliased = tuning_profile.view()
    assert aliased is not first
    assert aliased._selected_dids == {"DID_1101"}

    tuning_profile.set_paused(True)
    paused = tuning_profile.view()
    assert paused is not aliased and paused.paused
    tuning_profile.set_paused(False)
    assert not tuning_profile.view().paused

    # The caller still holds what it activated; changing that changes nothing.
    profile.mode22 = ("ECM_AIR_CHARGE",)
    profile.mode01["SPEED"] = 1.0
    assert tuning_profile.view().profile.mode22 == ("ECM_RPM",)
    assert set(tuning_profile.view().profile.mode01) == {"RPM"}

    tuning_profile.activate(profile, source="test")
    assert tuning_profile.view()._selected_dids == {"ECM_AIR_CHARGE"}


def test_configure_default_keeps_a_private_copy_too() -> None:
    default = CaptureProfile(name="default", mode01={"RPM": 1.0}, corpus_eligible=True)
    tuning_profile.configure_default(default)
    default.mode01["SPEED"] = 1.0
    assert set(tuning_profile.view().profile.mode01) == {"RPM"}
