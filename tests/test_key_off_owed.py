"""The key-off an ECM needs after a flash, until it has been seen off (W12.E2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from src.control.key_off_owed import MESSAGE, SILENT_S, KeyOffOwed
from src.features.bus_freshness import EcmHeard

FLASHED = "2027-01-01T22:36:11+00:00"


class _Truck:
    """One tick a second, and an ECM that sends frames while it is on."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.now = 1000.0
        self.heard = EcmHeard()
        self.replaying = False
        self.boot_canary()

    def boot_canary(self) -> None:
        self.watch = KeyOffOwed(
            self.directory,
            ecm_heard=lambda: self.heard,
            replaying=lambda: self.replaying,
            monotonic=lambda: self.now,
        )

    def run(self, seconds: float, *, ecm_on: bool) -> None:
        for _ in range(int(seconds)):
            self.now += 1.0
            if ecm_on:
                self.heard = EcmHeard(
                    datetime(2027, 1, 1, tzinfo=UTC) + timedelta(seconds=self.now)
                )
            self.watch.tick()

    @property
    def owed(self) -> bool:
        return self.watch.owed() is not None


@pytest.fixture
def truck(tmp_path: Path) -> _Truck:
    truck = _Truck(tmp_path)
    truck.run(5, ecm_on=True)
    assert not truck.owed
    truck.watch.mark(FLASHED)
    return truck


def test_it_is_owed_until_the_ecm_has_been_off_long_enough(truck: _Truck) -> None:
    truck.run(300, ecm_on=True)
    assert truck.watch.owed() == {"since": FLASHED, "message": MESSAGE}
    truck.run(SILENT_S - 5, ecm_on=False)
    truck.run(5, ecm_on=True)  # too short: back to the start
    truck.run(SILENT_S - 5, ecm_on=False)
    assert truck.owed
    truck.run(10, ecm_on=False)
    assert not truck.owed
    truck.boot_canary()
    assert not truck.owed


def test_an_ecm_that_never_came_back_was_not_switched_off(truck: _Truck) -> None:
    truck.run(600, ecm_on=False)
    assert truck.owed


@pytest.mark.parametrize("record", [None, b"\0" * 20])
def test_a_daemon_restart_still_says_it(truck: _Truck, record: bytes | None) -> None:
    if record is not None:  # a power cut: the file alone says one is owed
        (truck.directory / KeyOffOwed.FILENAME).write_bytes(record)
    truck.boot_canary()
    truck.run(300, ecm_on=True)
    assert truck.owed
    truck.run(SILENT_S + 2, ecm_on=False)
    assert not truck.owed


def test_a_recording_played_back_is_not_the_ecm(truck: _Truck) -> None:
    truck.run(5, ecm_on=True)
    truck.replaying = True
    truck.run(600, ecm_on=False)
    assert truck.owed
    truck.replaying = False
    truck.run(SILENT_S - 5, ecm_on=False)
    assert truck.owed


def test_a_second_flash_starts_it_again(truck: _Truck) -> None:
    truck.run(5, ecm_on=True)
    truck.run(SILENT_S - 5, ecm_on=False)
    truck.watch.mark("2027-01-01T23:00:00+00:00")
    truck.run(5, ecm_on=True)
    truck.run(SILENT_S - 5, ecm_on=False)
    assert truck.owed
