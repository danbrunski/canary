"""An update that waits for the vehicle to be parked, and the capture that waits for it.

2026-12-29: the Pi drove a day with a flash history that did not have the running
tune, and the update meant to fix it was refused because autostart had reopened a
capture three seconds after it was stopped.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.control import profile_capture, queued_update
from src.control.capture_autostart import CaptureAutostartRule
from src.control.profile_capture import CaptureAutostart
from src.control.queued_update import (
    PARKED_SECONDS,
    QueuedUpdateRunner,
    queue_update,
    read_queued_update,
)
from src.control.updater import (
    PICKUP_TIMEOUT_S,
    UpdatePaths,
    new_request,
    parse_request,
    update_waiting,
    utc_iso,
    write_request,
    write_status,
)
from src.vehicle_state import ECM_SILENT_STATES
from tests.app import auth_headers, make_app_client

ROUTE = "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
ONLINE = ROUTE + "wlan0\t00000000\t0101A8C0\t0003\t0\t0\t600\n"
T0 = 1_800_000_000.0


class Rig:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "net").mkdir()
        (tmp_path / "canary-update.path").write_text("[Path]\n")
        self.paths = UpdatePaths(
            request=tmp_path / "update_request",
            taken=tmp_path / "update_request.taken",
            status=tmp_path / "update_status",
            trigger_unit=tmp_path / "canary-update.path",
            proc_net=tmp_path / "net",
        )
        self.online(True)
        self.queue = tmp_path / "control" / "queued_update.json"
        self.state: str | None = "engine_running"
        self.now = T0
        monkeypatch.setattr("time.time", lambda: self.now)
        self.restart()

    def online(self, yes: bool) -> None:
        (self.paths.proc_net / "route").write_text(ONLINE if yes else ROUTE)

    def restart(self) -> None:
        self.runner = QueuedUpdateRunner(
            self.queue, lambda: self.state, update_paths=self.paths, clock=lambda: self.now
        )

    def park(self) -> bool:
        """Tick once as the ECM goes silent, and once when that has lasted."""
        self.state = "parked"
        assert self.runner.tick() is False
        self.now += PARKED_SECONDS
        return self.runner.tick()

    def finish(self, outcome: str) -> None:
        """The root runner takes the request and reports ``outcome``."""
        request = parse_request(self.paths.request.read_text(), now=self.now)
        self.paths.request.unlink()
        state = {"updated": "done", "refused": "refused"}.get(outcome, "failed")
        write_status(
            {"state": state, "outcome": outcome, "request_id": request.request_id},
            self.paths.status,
        )


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(tmp_path, monkeypatch)


def test_it_waits_out_the_drive_and_files_once_parked(rig: Rig) -> None:
    queue_update(rig.queue, full=True)
    for _ in range(3):
        rig.now += PARKED_SECONDS
        assert rig.runner.tick() is False
    assert rig.park() is True
    filed = parse_request(rig.paths.request.read_text(), now=rig.now)
    assert (filed.action, filed.full) == ("update", True)


def test_a_short_stop_starts_the_wait_again(rig: Rig) -> None:
    queue_update(rig.queue)
    rig.state = "parked"
    rig.runner.tick()
    rig.now += PARKED_SECONDS - 1
    rig.runner.tick()
    rig.state = "engine_running"
    rig.runner.tick()
    rig.state = "engine_off"
    rig.now += 2
    assert rig.runner.tick() is False and not rig.paths.request.exists()


@pytest.mark.parametrize("state", ["ignition_only", "passive", "replay", "unknown", None])
def test_only_a_silent_ecm_is_parked(rig: Rig, state: str | None) -> None:
    """Key-on may be a flash being prepared, and ``passive`` a flash in progress."""
    assert state not in ECM_SILENT_STATES
    queue_update(rig.queue)
    rig.state = state
    for _ in range(3):
        rig.now += PARKED_SECONDS
        assert rig.runner.tick() is False


def test_the_daemon_the_update_restarts_does_not_update_again(rig: Rig) -> None:
    queue_update(rig.queue)
    assert rig.park() is True
    rig.finish("updated")
    rig.restart()
    assert rig.park() is False
    assert read_queued_update(rig.queue) is None and not rig.paths.request.exists()


def test_no_internet_keeps_it_queued_until_a_run_gets_through(rig: Rig) -> None:
    """Parking switches the truck's Starlink off, so the first tries often find none."""
    queue_update(rig.queue)
    rig.online(False)
    assert rig.park() is False
    rig.online(True)  # a default route, and still no internet behind it
    assert rig.runner.tick() is True
    rig.finish("refused")
    assert rig.runner.tick() is False, "straight away is not a retry"
    rig.now += queued_update.RETRY_SECONDS
    assert rig.runner.tick() is True
    rig.finish("updated")
    assert rig.runner.tick() is False and read_queued_update(rig.queue) is None


def test_an_update_that_rolled_back_is_not_tried_again(rig: Rig) -> None:
    queue_update(rig.queue)
    assert rig.park() is True
    rig.finish("rolled_back")
    rig.now += queued_update.RETRY_SECONDS
    assert rig.runner.tick() is False and read_queued_update(rig.queue) is None


def test_a_file_that_is_not_a_queued_update_starts_nothing(rig: Rig) -> None:
    rig.queue.parent.mkdir()
    rig.queue.write_text('{"full": "yes"}')
    assert rig.park() is False


# --- the capture that must not start in front of it -------------------------


def test_an_update_waits_from_the_request_to_the_restart(rig: Rig) -> None:
    assert update_waiting(rig.paths) is False
    write_request(new_request("update", now=rig.now), rig.paths.request)
    assert update_waiting(rig.paths) is True
    rig.paths.request.rename(rig.paths.taken)  # systemd took it; no status yet
    assert update_waiting(rig.paths) is True
    rig.paths.taken.unlink()
    write_status(
        {"state": "updating", "action": "update", "updated_at": utc_iso(rig.now)}, rig.paths.status
    )
    assert update_waiting(rig.paths) is True
    write_status({"state": "done", "action": "update"}, rig.paths.status)
    assert update_waiting(rig.paths) is False


def test_a_request_nobody_picks_up_or_a_check_holds_nothing(rig: Rig) -> None:
    write_request(new_request("check", now=rig.now), rig.paths.request)
    assert update_waiting(rig.paths) is False
    write_request(new_request("update", now=rig.now), rig.paths.request)
    rig.now += PICKUP_TIMEOUT_S + 1
    assert update_waiting(rig.paths) is False


async def test_autostart_holds_while_an_update_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []

    async def start(request: Any) -> dict[str, Any]:
        started.append(request.profile)
        return {}

    waiting = True
    session: Any = SimpleNamespace(
        start=start, profile_store=SimpleNamespace(load=lambda: SimpleNamespace(by_name=bool))
    )
    live: Any = object()
    autostart = CaptureAutostart(
        session, live, lambda: None, tick_seconds=lambda: 3600.0, update_waiting=lambda: waiting
    )
    monkeypatch.setattr(
        profile_capture,
        "derive_from_live_source",
        lambda *_a, **_k: SimpleNamespace(state="engine_running", coolant_temp=80.0),
    )
    rule = CaptureAutostartRule(profile="tuning", coolant_min_c=None, start_after_ticks=1)
    autostart.arm(rule, publish=None)
    await autostart.tick()
    assert started == [] and "software update" in autostart.snapshot()["reason"]
    waiting = False
    await autostart.tick()
    assert started == ["tuning"]
    await autostart.aclose()


# --- the route ---------------------------------------------------------------


def test_the_route_queues_and_cancels(rig: Rig, tmp_path: Path) -> None:
    client = make_app_client(tmp_path, update_paths=rig.paths)
    auth = auth_headers()
    body = {"action": "update", "when": "parked"}
    queued = client.post("/control/update", json=body, headers=auth)
    assert queued.status_code == 202 and not rig.paths.request.exists()
    snapshot = client.get("/control/update", headers=auth).json()["update"]
    assert snapshot["queued"]["queued_at"] == queued.json()["queued"]["queued_at"]
    assert client.delete("/control/update/queued", headers=auth).json()["cancelled"] is True
    assert client.get("/control/update", headers=auth).json()["update"]["queued"] is None
    refused = client.post(
        "/control/update", json={"action": "check", "when": "parked"}, headers=auth
    )
    assert refused.status_code == 422
