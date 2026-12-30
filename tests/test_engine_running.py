"""When a stored session's engine ran, and the answer kept beside a finished one."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest

from src.storage import engine_running as er
from src.storage.engine_running import FINISHED_AFTER_S, engine_running
from src.storage.session_products import ENGINE_RUNNING_FILENAME

T0 = 1_800_000_000.0


Read = tuple[float, str, str, float]


def chunk(session: Path, number: int, *reads: Read, old: bool = True) -> None:
    session.mkdir(exist_ok=True)
    path = session / f"telemetry-{number:05d}.parquet"
    columns = ["timestamp", "source", "channel", "value_number"]
    frame = pd.DataFrame([(T0 + at, *rest) for at, *rest in reads], columns=columns)
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], unit="s", utc=True).astype(
        "datetime64[us, UTC]"
    )
    frame.to_parquet(path)
    if old:
        then = time.time() - 2 * FINISHED_AFTER_S
        os.utime(path, (then, then))


def rpm(*reads: tuple[float, float]) -> list[Read]:
    return [(at, "obd", "RPM", value) for at, value in reads]


def runs(session: Path) -> list[list[float]]:
    er._engine_running.cache_clear()
    found = engine_running(session).runs - T0
    return [[float(a), float(b)] for a, b in found]


def test_a_run_ends_at_its_last_running_read(tmp_path: Path) -> None:
    session = tmp_path / "s"
    chunk(session, 0, *rpm((0, 0), (1, 700), (2, 710), (3, 0)))
    chunk(session, 1, *rpm((4, 800), (10, 900), (14, 900)), (20, "gps", "SPEED", 0.0))
    assert runs(session) == [[1, 2], [4, 4], [10, 14]]
    found = engine_running(session)
    assert (found.first, found.last) == (T0, T0 + 20)
    assert found.seconds_in(None, None) == 5
    assert found.seconds_in(T0 + 1.5, T0 + 12) == 2.5
    assert found.seconds_in(T0 + 3, T0 + 5) == 0  # one read: it ran, for no known time
    assert found.seconds_in(T0 + 2, T0 + 4) is None
    assert found.seconds_in(T0 + 14, None) is None  # a stop at the last read


def test_a_chunk_rewritten_in_place_is_noticed(tmp_path: Path) -> None:
    """The directory's own mtime does not change for that."""
    session = tmp_path / "s"
    chunk(session, 0, *rpm((0, 700), (1, 700)))
    for _ in range(2):  # the first writes the sidecar, which changes it
        assert engine_running(session).runs[0].tolist() == [T0, T0 + 1]
    before = session.stat().st_mtime_ns
    chunk(session, 0, *rpm((0, 700), (1, 700), (2, 700)), old=False)
    assert session.stat().st_mtime_ns == before
    assert engine_running(session).runs[0].tolist() == [T0, T0 + 2]


def test_a_chunk_that_cannot_be_read_does_not_count(tmp_path: Path) -> None:
    session = tmp_path / "s"
    chunk(session, 0, *rpm((0, 700), (1, 700)))
    (session / "telemetry-00001.parquet").write_bytes(b"PAR1 cut short")
    pd.DataFrame({"other": [1]}).to_parquet(session / "telemetry-00002.parquet")
    assert runs(session) == [[0, 1]]


def test_the_polled_rpm_comes_before_the_broadcast_one(tmp_path: Path) -> None:
    session = tmp_path / "s"
    chunk(session, 0, (0, "decoded", "ECM_RPM", 900.0), (1, "decoded", "ECM_RPM", 900.0))
    assert runs(session) == [[0, 1]]
    chunk(session, 1, *rpm((5, 900), (6, 900)))
    assert runs(session) == [[5, 6]]


def test_a_finished_session_is_read_once_until_its_data_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = tmp_path / "s"
    chunk(session, 0, *rpm((0, 700), (1, 700)))
    assert runs(session) == [[0, 1]]
    assert (session / ENGINE_RUNNING_FILENAME).exists()

    def read(*_args: object) -> None:
        raise AssertionError("the chunks were read again")

    monkeypatch.setattr(er, "_read", read)
    assert runs(session) == [[0, 1]]
    np.testing.assert_array_equal(engine_running(session).runs, [[T0, T0 + 1]])  # to the bit
    chunk(session, 1, *rpm((2, 700)))
    with pytest.raises(AssertionError, match="read again"):
        runs(session)


@pytest.mark.parametrize("damage", ["{", "[]", '{"schema_version": 1}', "other version"])
def test_an_answer_that_does_not_fit_is_worked_out_again(tmp_path: Path, damage: str) -> None:
    session = tmp_path / "s"
    chunk(session, 0, *rpm((0, 700), (1, 700)))
    assert runs(session) == [[0, 1]]
    kept = session / ENGINE_RUNNING_FILENAME
    if damage == "other version":
        damage = json.dumps(json.loads(kept.read_text()) | {"schema_version": 0, "runs": []})
    kept.write_text(damage)
    assert runs(session) == [[0, 1]]
    assert json.loads(kept.read_text())["runs"] == [[T0, T0 + 1]]


def test_nothing_is_kept_for_a_session_still_being_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """And it costs its new chunks only."""
    session = tmp_path / "s"
    chunk(session, 0, *rpm((0, 700)))
    chunk(session, 1, *rpm((1, 700)), old=False)
    assert runs(session) == [[0, 1]]
    assert not (session / ENGINE_RUNNING_FILENAME).exists()
    opened: list[str] = []

    class Counted(pq.ParquetFile):  # type: ignore[misc, unused-ignore]
        def __init__(self, path: Path, **kwargs: Any) -> None:
            opened.append(path.name)
            super().__init__(path, **kwargs)  # type: ignore[no-untyped-call, unused-ignore]

    monkeypatch.setattr(pq, "ParquetFile", Counted)
    chunk(session, 2, *rpm((2, 700)), old=False)
    assert runs(session) == [[0, 2]]
    assert opened == ["telemetry-00002.parquet"]


def test_a_corpus_that_cannot_be_written_still_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(er, "write_json_sidecar", refuse)
    session = tmp_path / "s"
    chunk(session, 0, *rpm((0, 700), (1, 700)))
    assert runs(session) == [[0, 1]]
