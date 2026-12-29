"""H10.3 — a CAN socket that outlasts a stalled daemon, and a count of what it lost.

There is no SocketCAN here (nor in CI), so the kernel side is checked on a UDP
socket: ``SO_RCVBUF`` and ``SO_MEMINFO`` belong to the socket layer, and a UDP
socket drops on a full buffer in the same way.
"""

from __future__ import annotations

import ast
import asyncio
import logging
import re
import socket
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import can
import pytest

from src.collection import can_bus, can_obd_collector
from src.collection.can_bus import RECEIVE_BUFFER_BYTES, add_drops, open_bus, socket_drops
from src.collection.obd_scheduler import CanObdSpec
from src.collection.queueing import CollectorHandoffStats
from src.collection.reconnect import ReconnectPolicy
from src.collection.vehicle_power import VehiclePower
from src.config import CanBusConfig
from src.paths import REPO_ROOT
from tests.waits import wait_until


@pytest.fixture
def sock() -> Iterator[socket.socket]:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        yield receiver


def _bus(sock: socket.socket) -> can.BusABC:
    return SimpleNamespace(socket=sock)  # type: ignore[return-value]


def _stall_through(sock: socket.socket, frames: int) -> tuple[int, int]:
    """Send ``frames`` while nobody reads, then read: (received, dropped)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        for _ in range(frames):
            sender.sendto(b"x" * 16, sock.getsockname())
    sock.settimeout(0.05)
    received = 0
    while True:
        try:
            sock.recv(64)
        except TimeoutError:
            break
        received += 1
    dropped = socket_drops(_bus(sock))
    assert dropped is not None
    return received, dropped


def test_every_frame_a_stall_loses_is_counted(sock: socket.socket) -> None:
    """The known answer: what was read plus what was dropped is what was sent."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
    assert socket_drops(_bus(sock)) == 0
    received, dropped = _stall_through(sock, 300)
    assert dropped > 0
    assert received + dropped == 300


def test_an_opened_bus_holds_a_stall_the_small_buffer_lost(
    sock: socket.socket, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
    monkeypatch.setattr(can, "Bus", lambda **_kwargs: _bus(sock))
    # Under this machine's own net.core.rmem_max, which is not raised here.
    open_bus(interface="socketcan", channel="can0")
    assert _stall_through(sock, 200) == (200, 0)


def test_a_capped_buffer_is_reported_and_a_granted_one_is_not(
    sock: socket.socket, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(can, "Bus", lambda **_kwargs: _bus(sock))
    monkeypatch.setattr(can_bus, "RECEIVE_BUFFER_BYTES", 32 * 1024)
    with caplog.at_level(logging.WARNING, logger=can_bus.__name__):
        open_bus(channel="can0")
        assert not caplog.records
        monkeypatch.setattr(can_bus, "RECEIVE_BUFFER_BYTES", 2**30 - 1)
        open_bus(channel="can0")
    (record,) = caplog.records
    assert "net.core.rmem_max" in record.getMessage()
    fields: dict[str, Any] = record.__dict__
    assert fields["channel"] == "can0"
    assert fields["granted_bytes"] < fields["wanted_bytes"]


def test_a_bus_with_no_kernel_socket_has_unknown_drops_not_zero(sock: socket.socket) -> None:
    with can.Bus(interface="virtual", channel="h10-no-socket") as virtual:
        assert socket_drops(virtual) is None
    sock.close()
    assert socket_drops(_bus(sock)) is None


def test_drops_add_across_sockets_and_stay_unknown_only_when_both_are() -> None:
    assert add_drops(None, None) is None
    assert add_drops(None, 3) == 3
    assert add_drops(4, None) == 4
    assert add_drops(4, 3) == 7


def test_the_installed_kernel_limit_allows_the_buffer() -> None:
    text = (REPO_ROOT / "systemd" / "sysctl-canary.conf").read_text(encoding="utf-8")
    match = re.search(r"^net\.core\.rmem_max = (\d+)$", text, flags=re.MULTILINE)
    assert match is not None
    assert int(match.group(1)) >= RECEIVE_BUFFER_BYTES


def test_only_can_bus_constructs_a_bus() -> None:
    """A bus built anywhere else would have the small buffer back."""
    offenders = []
    for path in sorted((REPO_ROOT / "src").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "Bus(" not in source or path == Path(can_bus.__file__):
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call) and ast.unparse(node.func) in (
                "can.Bus",
                "can.interface.Bus",
                "can.ThreadSafeBus",
            ):
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}")
    assert offenders == []


def test_the_buffer_does_not_hold_frames_so_long_their_stamps_are_refused() -> None:
    """A backlog older than the kernel-stamp skew limit would be restamped with
    the time it was read. At the Xterra's rate the full buffer stays inside it."""
    from src.collection.frame_time import KERNEL_STAMP_MAX_SKEW_SECONDS

    bytes_per_frame, frames_per_second = 986, 1600
    held = 2 * RECEIVE_BUFFER_BYTES / bytes_per_frame / frames_per_second
    assert 1.0 < held < KERNEL_STAMP_MAX_SKEW_SECONDS


def test_the_obd_collector_adds_up_kernel_drops_across_a_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H10.3: each socket has its own count, and closing one loses it."""

    class _Bus:
        def __init__(self, drops: int) -> None:
            self.drops: int | None = drops

        def shutdown(self) -> None:
            self.drops = None  # a closed socket answers nothing

    buses = [_Bus(4), _Bus(3)]
    opened = iter(buses)

    def fake_loop(
        bus: _Bus,
        _spec: object,
        *,
        stop_event: threading.Event,
        on_scheduler_metrics: Any,
        **_: Any,
    ) -> None:
        on_scheduler_metrics(SimpleNamespace(by_tier={}, readings_emitted=0))
        if bus is buses[0]:
            raise OSError(5, "Input/output error")
        stop_event.wait()

    monkeypatch.setattr(can_obd_collector, "run_can_obd_loop", fake_loop)
    monkeypatch.setattr(can_obd_collector, "socket_drops", lambda bus: bus.drops)
    reports: list[CollectorHandoffStats] = []

    async def run() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(
            can_obd_collector.collect_can_obd_from_config(
                CanObdSpec(
                    can=CanBusConfig(interface="virtual", channel="x", bitrate=500000), pids=()
                ),
                asyncio.Queue(),
                stop,
                factory=lambda _spec: next(opened),  # type: ignore[arg-type,return-value]
                reconnect_policy=ReconnectPolicy(
                    initial_delay_seconds=0.01, max_delay_seconds=0.01
                ),
                on_handoff_stats=reports.append,
                power=VehiclePower(),
            )
        )
        await wait_until(lambda: bool(reports) and reports[-1].reconnects == 1, what="the second")
        stop.set()
        await asyncio.wait_for(task, 5)

    asyncio.run(run())
    assert reports[-1].socket_dropped == 7
    assert reports[-1].to_dict()["socket_dropped"] == 7
