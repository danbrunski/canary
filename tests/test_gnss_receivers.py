"""The dated GPS receivers of a vehicle profile (``src/vehicle/gnss_receivers.py``)."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from src.paths import DATA_DIR
from src.vehicle.gnss_receivers import (
    GNSS_RECEIVERS_FILENAME,
    GnssReceivers,
    load_gnss_receivers,
)

XTERRA = DATA_DIR / "nissan-xterra-2008" / GNSS_RECEIVERS_FILENAME


def _receiver(name: str, start: datetime, end: datetime | None) -> dict[str, Any]:
    return {
        "id": name,
        "description": "a receiver",
        "fitted_from": start,
        "fitted_until": end,
        "speed_delay": {
            "seconds": 0.5,
            "drive_fits_s": {"a": 0.4, "b": 0.5, "c": 0.6},
            "evidence": "three drives",
        },
    }


JAN, FEB, MAR = (datetime(2026, month, 1, tzinfo=UTC) for month in (1, 2, 3))


def _file() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "receivers": [_receiver("first", JAN, FEB), _receiver("second", MAR, None)],
    }


def test_the_receiver_of_a_date_is_the_one_fitted_then() -> None:
    receivers = GnssReceivers.model_validate(_file())
    ids = {
        when: found.id if (found := receivers.at(when)) is not None else None
        for when in (datetime(2025, 12, 31, tzinfo=UTC), JAN, FEB, MAR)
    }
    assert list(ids.values()) == [None, "first", None, "second"]


def test_a_delay_that_is_not_the_median_of_its_fits_is_refused() -> None:
    data = _file()
    data["receivers"][0]["speed_delay"]["seconds"] = 0.6
    with pytest.raises(ValueError, match="median of its 3 drive fits is 0.5"):
        GnssReceivers.model_validate(data)


def test_two_receivers_at_once_are_refused() -> None:
    data = _file()
    for end in (None, datetime(2026, 3, 2, tzinfo=UTC)):
        overlapping = copy.deepcopy(data)
        overlapping["receivers"][0]["fitted_until"] = end
        with pytest.raises(ValueError, match="fitted at the same time"):
            GnssReceivers.model_validate(overlapping)


def test_no_file_is_none_declared_and_a_broken_one_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / GNSS_RECEIVERS_FILENAME
    assert load_gnss_receivers(path) is None
    path.write_text("schema_version: 1\nreceivers: []\n")
    with pytest.raises(ValueError, match="gnss_receivers.yaml is invalid"):
        load_gnss_receivers(path)


def test_the_xterra_declares_the_two_receivers_it_has_measured() -> None:
    receivers = load_gnss_receivers(XTERRA)
    assert receivers is not None
    assert {r.id: r.speed_delay.seconds for r in receivers.receivers} == {
        "usb_pre_hat": 1.55,
        "hat_rev_2_0": 0.5,
    }
    # The rev 2.1 HAT (2026-11-20) has never had a fix on a drive: not declared.
    assert receivers.at(datetime(2026, 12, 25, tzinfo=UTC)) is None
