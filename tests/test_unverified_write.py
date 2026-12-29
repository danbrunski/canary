"""W10: what a daemon start does about a flash that never verified.

Found on the bench on 2026-12-29 by restarting the daemon with the RAM kernel
still running. The start fell back to the truck's profile, where no repair was
owed, and polled on the id the kernel listens to until the kernel was stuck.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from src.collection import tx_gate
from src.control.unverified_write import (
    REPAIR_HOLDER,
    UnverifiedWrite,
    hold_for_repair,
    profiles_with_unverified_write,
)


def _mark(directory: Path, *, age: float = 0.0) -> Path:
    UnverifiedWrite(directory).mark(
        (8, 15), image_sha256="a" * 64, at="2026-12-29T00:00Z", whole_flash=False
    )
    path = directory / UnverifiedWrite.FILENAME
    stamp = path.stat().st_mtime - age
    os.utime(path, (stamp, stamp))
    return path


def test_it_names_every_vehicle_with_an_unverified_flash_newest_first(tmp_path: Path) -> None:
    _mark(tmp_path / "truck", age=60)
    _mark(tmp_path / "bench")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "erase_cycles.json").write_text("{}")
    assert profiles_with_unverified_write(tmp_path) == ("bench", "truck")


def test_no_flash_has_ever_run_here(tmp_path: Path) -> None:
    assert profiles_with_unverified_write(tmp_path / "never") == ()


def test_the_ecm_is_held_while_a_repair_is_owed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _mark(tmp_path)
    with caplog.at_level(logging.ERROR):
        assert hold_for_repair(tmp_path) is True
    assert tx_gate.claim_held(REPAIR_HOLDER) and tx_gate.is_passive()
    assert "operation: repair" in caplog.text


def test_a_record_that_cannot_be_read_still_holds_it(tmp_path: Path) -> None:
    """It says a write was not finished, only not which."""
    _mark(tmp_path).write_text("{")
    assert hold_for_repair(tmp_path) is True
    assert tx_gate.is_passive()


def test_nothing_is_held_when_nothing_is_owed(tmp_path: Path) -> None:
    assert hold_for_repair(tmp_path) is False
    assert not tx_gate.is_passive()
