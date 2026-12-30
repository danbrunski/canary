"""When a stored session's engine ran, from its rpm reads.

Opening every chunk of a long session takes seconds, so the answer for a finished one is
kept beside it (``engine_running.json``), keyed on the chunks it was read from. It holds no
more than the data says: whoever asks what happened while the engine ran
(:mod:`src.storage.ram_table_record`) works that out from here each time.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Any

import numpy as np

from src.operating import ENGINE_RUNNING_MIN_RPM
from src.storage.session_files import (
    PARQUET_PATTERN,
    footer_time_range,
    session_files_fingerprint,
)
from src.storage.session_products import ENGINE_RUNNING_FILENAME, read_engine_running
from src.storage.sidecar import write_json_sidecar

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
#: The engine ran between two running reads no further apart than this.
JOINED_WITHIN_S = 5.0
#: A session whose newest chunk is older than this is finished. The writer adds one every
#: few seconds.
FINISHED_AFTER_S = 600.0
#: The rpm channels a session may hold; the first one stored is read.
_RPM_CHANNELS = (("obd", "RPM"), ("decoded", "ECM_RPM"))

_Array = np.ndarray[Any, Any]


@dataclass(frozen=True)
class EngineRunning:
    """Seconds since the epoch."""

    #: The first and the last stored sample of any channel; ``None`` when unknown.
    first: float | None
    last: float | None
    #: From the first to the last read of each run of the engine: ``[[start, end], ...]``.
    runs: _Array

    def seconds_in(self, start: float | None, end: float | None) -> float | None:
        """How long the engine ran in ``(start, end)`` (``None``: open). ``None`` when no
        read in it shows the engine running."""
        low = -np.inf if start is None else start
        high = np.inf if end is None else end
        begun, ended = self.runs[:, 0], self.runs[:, 1]
        inside = (begun < high) & (ended > low)
        if not inside.any():
            return None
        return float((np.minimum(ended, high) - np.maximum(begun, low))[inside].sum())


def engine_running(session: Path) -> EngineRunning:
    """When ``session``'s engine ran. An unfinished session is read and nothing is kept."""
    files = session_files_fingerprint(session)["files"]
    return _engine_running(session, json.dumps(files, sort_keys=True))


@lru_cache(maxsize=256)
def _engine_running(session: Path, listed: str) -> EngineRunning:
    files = json.loads(listed)
    key = sha256(listed.encode()).hexdigest()
    kept = _kept(session, key)
    if kept is not None:
        return kept
    found = _read(session, files)
    age = time.time() - max((f["mtime_ns"] / 1e9 for f in files), default=np.inf)
    if age > FINISHED_AFTER_S:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "data": key,
            "first": found.first,
            "last": found.last,
            "runs": found.runs.tolist(),
        }
        try:
            write_json_sidecar(session / ENGINE_RUNNING_FILENAME, payload)
        except OSError:  # a read-only corpus
            log.debug("could not keep when the engine ran in %s", session, exc_info=True)
    return found


def _kept(session: Path, key: str) -> EngineRunning | None:
    held = read_engine_running(session)
    if held is None or (held.get("schema_version"), held.get("data")) != (SCHEMA_VERSION, key):
        return None
    try:
        runs = np.asarray(held["runs"], dtype=float).reshape(-1, 2)
        return EngineRunning(held["first"], held["last"], runs)
    except (KeyError, TypeError, ValueError):
        return None


def _read(session: Path, files: list[dict[str, Any]]) -> EngineRunning:
    chunks = [
        _chunk(session / f["name"], f["size"], f["mtime_ns"])
        for f in files
        if Path(f["name"]).match(PARQUET_PATTERN)
    ]
    ranges = [found for found, _ in chunks if found is not None]
    first = min((low for low, _ in ranges), default=None)
    last = max((high for _, high in ranges), default=None)
    for channel in _RPM_CHANNELS:
        reads = [of[channel] for _, of in chunks if channel in of]
        if reads:
            return EngineRunning(first, last, _runs(np.concatenate(reads)))
    return EngineRunning(first, last, np.empty((0, 2)))


#: By size and mtime, so an unfinished session costs its new chunks only.
@lru_cache(maxsize=1024)
def _chunk(
    path: Path, _size: int, _mtime_ns: int
) -> tuple[tuple[float, float] | None, dict[tuple[str, str], _Array]]:
    """A chunk's time range, and ``[time, rpm]`` of the first rpm channel in it."""
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    try:
        with pq.ParquetFile(path, read_dictionary=["source", "channel"]) as chunk:  # type: ignore[no-untyped-call, unused-ignore]
            found = footer_time_range(chunk.metadata)
            table = chunk.read(columns=["timestamp", "source", "channel", "value_number"])  # type: ignore[no-untyped-call, unused-ignore]
    except MemoryError:  # the process, not the chunk
        raise
    except Exception:  # noqa: BLE001 - a corrupt/truncated chunk just doesn't count
        return None, {}
    span = None if found is None else (found[0].timestamp(), found[1].timestamp())
    for source, channel in _RPM_CHANNELS:
        here = pc.equal(table["channel"], channel)  # type: ignore[attr-defined, unused-ignore]
        wanted = pc.and_(here, pc.equal(table["source"], source))  # type: ignore[attr-defined, unused-ignore]
        rows = table.filter(wanted).select(["timestamp", "value_number"]).drop_null()
        if rows.num_rows:
            stamps = rows["timestamp"].cast(pa.timestamp("us", tz="UTC"), safe=False)
            seconds = stamps.cast(pa.int64()).to_numpy() / 1e6
            return span, {(source, channel): np.column_stack([seconds, rows["value_number"]])}
    return span, {}


def _runs(reads: _Array) -> _Array:
    reads = reads[np.argsort(reads[:, 0], kind="stable")]
    times, running = reads[:, 0], reads[:, 1] >= ENGINE_RUNNING_MIN_RPM
    joined = running[1:] & running[:-1] & (np.diff(times) <= JOINED_WITHIN_S)
    begins = running & ~np.concatenate([[False], joined])
    ends = running & ~np.concatenate([joined, [False]])
    return np.column_stack([times[begins], times[ends]])


__all__ = [
    "FINISHED_AFTER_S",
    "JOINED_WITHIN_S",
    "EngineRunning",
    "engine_running",
]
