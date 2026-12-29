"""H10.4 — the daemon's stalls, counted from what it stored."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from src.analysis.daemon_stalls import (
    Stall,
    StallsRefusedError,
    can_silence,
    find_stalls,
    match_pauses,
    measure,
)
from src.storage.parquet_writer import write_records_to_parquet
from src.telemetry import SENSOR_SOURCE, TelemetryRecord
from tools import daemon_stalls as tool

START = 1_798_000_000.0


def _every(seconds: float, count: int, holes: dict[float, float] | None = None) -> np.ndarray:
    """``count`` stamps ``seconds`` apart, with ``{at: length}`` cut out."""
    stamps = np.arange(count) * seconds
    for at, length in (holes or {}).items():
        stamps = stamps[(stamps <= at) | (stamps >= at + length)]
    return stamps


def test_a_hole_is_a_stall_and_ordinary_jitter_is_not() -> None:
    stamps = _every(0.01, 2000, {5.0: 0.27, 10.0: 0.04})
    stalls, long_holes = find_stalls(stamps)
    assert [(round(s.start, 2), round(s.ms)) for s in stalls] == [(5.0, 270)]
    assert long_holes == 0


def test_holes_a_record_apart_are_one_stall_and_a_second_long_hole_is_none() -> None:
    stamps = _every(0.01, 3000, {5.0: 0.14, 5.16: 0.13, 12.0: 0.09, 13.0: 0.09, 20.0: 1.5})
    stalls, long_holes = find_stalls(stamps)
    assert [round(s.ms) for s in stalls] == [290, 90, 90]
    assert long_holes == 1


def test_can_silence_counts_only_the_time_nothing_was_stored() -> None:
    silent, times = can_silence(_every(0.005, 4000, {5.0: 0.12, 9.0: 0.13}))
    assert times == 2
    assert silent == pytest.approx(0.25, abs=1e-6)


def _session(root: Path, *, spacing: float = 0.01, name: str = "2026-12-27T151142") -> Path:
    """20 s of a 100 Hz port and a 200 Hz bus. The daemon stops for 270 ms; the
    bus is stored for the first 140 ms of it, as in the real captures."""
    records = [
        TelemetryRecord.from_epoch(
            START + t, source=SENSOR_SOURCE, channel="PORT_V1_VOLTAGE", value=1.0, unit="V"
        )
        for t in _every(spacing, int(20 / spacing), {5.0: 0.27})
    ]
    records += [
        TelemetryRecord.can(START + t, 0x231, b"\x00" * 8)
        for t in _every(0.005, 4000, {5.14: 0.13})
    ]
    session = root / name
    write_records_to_parquet(sorted(records, key=lambda r: r.timestamp), session)
    return session


def test_a_stored_session_gives_the_stall_and_the_frames_it_cost(tmp_path: Path) -> None:
    report = measure(_session(tmp_path))
    assert [round(stall.ms) for stall in report.stalls] == [270]
    assert report.stalls[0].start == pytest.approx(START + 5.0, abs=1e-3)
    assert report.can_silent_seconds == pytest.approx(0.13, abs=1e-3)
    assert report.can_silences == 1
    assert report.per_hour == pytest.approx(180, rel=0.01)


def test_a_session_that_cannot_show_a_stall_is_refused_not_scored_zero(tmp_path: Path) -> None:
    with pytest.raises(StallsRefusedError, match="0 samples of NO_SUCH_CHANNEL"):
        measure(_session(tmp_path), channel="NO_SUCH_CHANNEL")
    with pytest.raises(StallsRefusedError, match="every 100 ms, too slowly"):
        measure(_session(tmp_path, spacing=0.1, name="2026-12-27T161142"))


def _pause(at: float, ms: float) -> dict[str, object]:
    return {"at": datetime.fromtimestamp(START + at, UTC).isoformat(), "ms": ms, "generation": 2}


def test_a_stall_is_explained_only_by_a_collection_at_the_same_time() -> None:
    stalls = [Stall(START + t, START + t + 0.27) for t in (1.0, 50.0, 100.0, 150.0)]
    match = match_pauses(stalls, [_pause(50.01, 260), _pause(100.5, 260), _pause(150.02, 260)])
    assert [round(s.start - START) for s in match.explained] == [50, 150]
    assert [round(s.start - START) for s in match.unexplained] == [100]
    assert match.before_the_record == 1


def test_no_pauses_explain_nothing_and_accuse_nothing() -> None:
    match = match_pauses([Stall(START, START + 0.27)], [])
    assert (match.explained, match.unexplained, match.before_the_record) == ((), (), 1)


def test_the_tool_reports_matches_and_names_a_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    session = _session(tmp_path)
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"gc": {"long_pauses": [_pause(5.0, 268)]}}))
    assert tool.main([str(session), "--status", str(status)]) == 0
    out = capsys.readouterr().out
    assert "2026-12-27T151142" in out and "0.1 s (0.65 %)" in out
    assert "explain 1 stalls, not 0" in out

    status.write_text(json.dumps({"gc": {"long_pauses_total": 3}}))  # the compact view
    assert tool.main([str(session), "--status", str(status)]) == 2
    assert "full view" in capsys.readouterr().err
    assert tool.main([str(session), "--channel", "NOPE"]) == 2
    assert "refused" in capsys.readouterr().err
