"""The trip-summary sidecar's persisted output, pinned (R26.5, R22 shared rules).

``trip_summary.json`` is a persisted format: ``TripSummary.to_dict()`` is what
the dashboard, the MCP tool and the trend views read back. Moving the code that
produces it (``signals/derived.py`` to ``signals/trip.py``) must not change a
byte. The golden files were written from the code *before* the move.

Regenerate deliberately (a change to the math bumps the sidecar's
``SCHEMA_VERSION`` too):
``.venv/bin/python -m tests.test_trip_summary_pin``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src.analysis.trip_summary_sidecar import (
    SCHEMA_VERSION,
    TRIP_SUMMARY_FILENAME,
    write_trip_summary,
)
from src.config import VehicleParameters
from src.signals import derived, trip
from src.signals.speed_correction import SpeedCorrection
from src.signals.trip import TripSummary, summarize_trip

FIXTURES = Path(__file__).parent / "fixtures" / "trip_summary"
GOLDEN = FIXTURES / "golden.json"
SIDECAR_GOLDEN = FIXTURES / "trip_summary.json"
NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)

VEHICLE = VehicleParameters(displacement_l=4.0)
CORRECTIONS = {
    "uncorrected": SpeedCorrection.unmeasured("test frame: no measured ratio"),
    "road_0_9203": SpeedCorrection.measured(0.9203, "test: the Xterra's obd:SPEED ratio"),
}


def _drive() -> pd.DataFrame:
    """A 1 Hz drive: key-on idle, a wait at the line, a standing-start pull past
    60 mph and the quarter mile, a cruise with a stretch of decel fuel cut, a
    stop and idle. Every column the summary reads is present."""
    wait = [0.0] * 12
    pull = [min(7.5 * t, 150.0) for t in range(1, 31)]
    cruise = [150.0] * 20
    slow = [150.0 - 10.0 * t for t in range(1, 15)]
    stop = [0.0] * 14
    speed = np.array([*wait, *pull, *cruise, *slow, *stop])
    n = len(speed)
    rpm = np.where(speed > 0.0, 1500.0 + 15.0 * speed, 750.0)
    rpm[:3] = 0.0
    maf = np.where(speed > 0.0, 6.0 + 0.2 * speed, 3.0)
    phi = np.ones(n)
    phi[60:66] = 0.0
    ts = pd.date_range("2026-12-08T10:00:00Z", periods=n, freq="1s")
    return pd.DataFrame(
        {
            "session": "pin",
            "timestamp": ts,
            "obd:SPEED": speed,
            "obd:RPM": rpm,
            "obd:MAF": maf,
            "obd:COMMANDED_EQUIV_RATIO": phi,
        }
    )


def _summaries() -> dict[str, dict[str, object]]:
    frame = _drive()
    out: dict[str, dict[str, object]] = {
        name: summarize_trip(frame, VEHICLE, speed_correction=correction).to_dict()
        for name, correction in CORRECTIONS.items()
    }
    out["empty"] = summarize_trip(
        pd.DataFrame(), VEHICLE, speed_correction=CORRECTIONS["uncorrected"]
    ).to_dict()
    return out


def _sidecar_text(directory: Path) -> str:
    summary = summarize_trip(_drive(), VEHICLE, speed_correction=CORRECTIONS["road_0_9203"])
    session = directory / "2026-12-08T100000"
    session.mkdir()
    return write_trip_summary(session, summary, now=NOW).read_text()


def test_the_pinned_drive_reaches_the_events() -> None:
    """The fixture must exercise what it pins: a 0-60, a quarter mile, idle, fuel cut."""
    road = _summaries()["road_0_9203"]
    assert road["zero_to_60_mph_s"] is not None
    assert road["quarter_mile_s"] is not None
    assert road["quarter_mile_trap_kph"] is not None
    assert road["idle_time_s"] and road["engine_running_s"]


def test_summarize_trip_output_is_unchanged() -> None:
    # Exact, not approximate: the persisted JSON is what is pinned.
    assert json.dumps(_summaries(), indent=2, sort_keys=True) == GOLDEN.read_text().rstrip("\n")


def test_the_sidecar_file_is_byte_identical(tmp_path: Path) -> None:
    assert _sidecar_text(tmp_path) == SIDECAR_GOLDEN.read_text()


def test_the_pin_names_the_schema_version_it_was_taken_at() -> None:
    assert json.loads(SIDECAR_GOLDEN.read_text())["schema_version"] == SCHEMA_VERSION


def test_derived_reexports_the_trip_objects() -> None:
    """``from src.signals.derived import TripSummary, summarize_trip`` still works (R26.5)."""
    assert derived.TripSummary is trip.TripSummary
    assert derived.summarize_trip is trip.summarize_trip
    for name in ("TripSummary", "summarize_trip"):
        assert name in derived.__all__
    with pytest.raises(AttributeError):
        derived.no_such_name  # noqa: B018


def test_the_summary_type_is_the_trip_summary() -> None:
    assert isinstance(
        summarize_trip(_drive(), VEHICLE, speed_correction=CORRECTIONS["uncorrected"]),
        TripSummary,
    )


if __name__ == "__main__":
    import tempfile

    FIXTURES.mkdir(parents=True, exist_ok=True)
    GOLDEN.write_text(json.dumps(_summaries(), indent=2, sort_keys=True) + "\n")
    with tempfile.TemporaryDirectory() as tmp:
        SIDECAR_GOLDEN.write_text(_sidecar_text(Path(tmp)))
    print("wrote", GOLDEN, SIDECAR_GOLDEN, TRIP_SUMMARY_FILENAME)
