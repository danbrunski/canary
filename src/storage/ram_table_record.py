"""Which tuning tables the ECM ran during a session (W12.E4).

A tune can be changed in the ECM's RAM without a flash, so the flash history alone does not
say what a drive ran. The daemon appends every change, restart and read to the session's
``ram_tables.jsonl`` (:mod:`src.control.ram_table_job`), each row with the whole live
window, and all but the ``running`` rows of known tables to one file for the vehicle. In
either, the newest row at or before a moment says what ran then; :func:`ran_tables` reads a
session's back and :func:`vehicle_tables` the vehicle's.

What a row says:

- ``read``, ``running``, ``kept``, ``applied``, ``restored``: the ECM ran these tables from
  then on.
- ``unknown``, or any other row without tables: a change broke off. Nobody knows what ran
  until the next row that names tables.
- ``running`` without tables: a session began, and nobody knew what the ECM ran.
- ``stopped``: the ECM went quiet. It is written when the ECM is next heard, so it can open
  the next session, with a time before that session's data. A restart loads the flashed
  tables, but frames CANary lost in a stall of its own look the same. CANary's own ROM is
  read again at once, and that read, dated back to the stop, says which it was; without
  one, what ran is not known. No other ROM is read unasked, so there the stop is all there
  is, and it means the flashed tables.

Between two rows nothing changed the ECM's tables, so what a ``read`` finds after a stop or
after such a beginning has run since then.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.storage.engine_running import engine_running
from src.storage.session_files import session_first_sample
from src.timefmt import assume_utc

#: The record's name in a session directory.
RAM_TABLE_RECORD = "ram_tables.jsonl"

#: Tables the engine ran for less than this in a session do not name its tune: the seconds
#: on the flashed ones after a start, before CANary loads the operator's again.
NAMING_MIN_ENGINE_SECONDS = 30.0

FLASHED, UNKNOWN = "flashed", "unknown"

#: Rows that only report what the ECM was already running. CANary is the only writer and
#: records its own changes and every ECM stop, so the first of these holds from the
#: session's start.
_REPORTS = frozenset({"read", "running", "kept"})
#: The operator's approval ended; what the ECM runs did not change.
_SAYS_NOTHING = frozenset({"forgotten"})

#: Whether an ECM stop at a time (seconds) means the flashed tables ran from then on
#: (``TuneRevisionRegistry.restart_loads_flash``, or the program of the image in hand).
RestartRule = Callable[[float], bool]


@dataclass(frozen=True)
class RanTables:
    """``[start, end)`` seconds (``None``: open) and what the ECM ran over it."""

    start: float | None
    end: float | None
    #: ``None``: not known, or the flashed tables of an ECM nobody read.
    table_id: str | None
    flashed_table_id: str | None
    window: bytes | None
    known: bool = True

    @property
    def changed(self) -> bool:
        """Known to have run other tables than the flashed ones."""
        return self.known and self.table_id != self.flashed_table_id

    @property
    def state(self) -> str:
        """:data:`FLASHED`, :data:`UNKNOWN` or the id of the tables that replaced them."""
        if not self.known:
            return UNKNOWN
        return str(self.table_id) if self.changed else FLASHED


def _row(line: str, last: float) -> tuple[str, RanTables]:
    """One line; an unreadable one still ends what was known before it."""
    try:
        raw = json.loads(line)
        at = assume_utc(datetime.fromisoformat(raw["at"])).timestamp()
        window = None if raw["table_hex"] is None else bytes.fromhex(raw["table_hex"])
        known = window is not None
        table = raw["table_id"] if known else None
        return str(raw["event"]), RanTables(
            at, None, table, raw["flashed_table_id"], window, known=known
        )
    except (KeyError, TypeError, ValueError):
        return "unreadable", RanTables(last, None, None, None, None, known=False)


def _spans(path: Path, restart_loads_flash: RestartRule) -> tuple[bool, list[RanTables]]:
    """The stretch from each row to the next, and whether the first one says what ran
    before it too."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, NotADirectoryError):
        return False, []
    rows: list[tuple[str, RanTables]] = []
    last = -math.inf
    for line in text.splitlines():
        if not line.strip():
            continue
        event, row = _row(line, last)
        assert row.start is not None
        last = row.start
        if event not in _SAYS_NOTHING:
            rows.append((event, row))
    # Stable: of two rows at one instant the later line is the newer.
    rows.sort(key=lambda r: r[1].start if r[1].start is not None else -math.inf)
    out: list[RanTables] = []
    flashed: str | None = None
    holds_before = False
    since: float | None = None  # what the next report finds has run since then
    for event, row in rows:
        assert row.start is not None
        if event == "stopped" and restart_loads_flash(row.start):
            row = RanTables(row.start, None, flashed, flashed, None)
        flashed = row.flashed_table_id or flashed
        if not out:  # an ECM nobody read before it stopped: as sure as with no record
            holds_before = event in _REPORTS or (event == "stopped" and row.known)
        if since is not None and event in _REPORTS and row.known:
            row = replace(row, start=since)
            out.pop()
        settles_nothing = event == "stopped" or (event == "running" and not row.known)
        since = row.start if settles_nothing else None
        if out:
            out[-1] = replace(out[-1], end=row.start)
        out.append(row)
    return holds_before, out


def _merged(spans: Sequence[RanTables]) -> list[RanTables]:
    """Without the stretches that took no time, and each run of the same tables as one."""
    out: list[RanTables] = []
    for span in spans:
        if span.start is not None and span.start == span.end:
            continue
        held = out[-1] if out else None
        if held is None or not _same_tables(held, span):
            out.append(span)
        else:
            # An ECM taken to run its flashed tables has none on record; a later read does.
            told = span if held.window is None else held
            out[-1] = replace(told, start=held.start, end=span.end)
    return out


def _same_tables(a: RanTables, b: RanTables) -> bool:
    ids = {a.flashed_table_id, b.flashed_table_id} - {None}
    return a.state == b.state and (not a.known or len(ids) < 2)


def ran_tables(
    session: Path, *, restart_loads_flash: RestartRule, live: bool = False
) -> list[RanTables]:
    """What the ECM ran over ``session``, in time order, from its first stored sample to
    its last; empty when nothing was recorded. The first stretch and the last are open.

    A stretch before the first row that settles it is an unknown one. ``live``: the session
    is still being written, so its end is not known and nothing is cut there."""
    holds_before, spans = _spans(Path(session) / RAM_TABLE_RECORD, restart_loads_flash)
    if not spans:
        return []
    first = spans[0]
    if holds_before:
        spans[0] = replace(first, start=None)
    else:
        spans.insert(0, RanTables(None, first.start, None, None, None, known=False))
    spans = _merged(spans)
    if len({s.state for s in spans}) > 1:
        spans = _clipped(spans, *_stored_span(Path(session), live=live))
    spans[0] = replace(spans[0], start=None)
    spans[-1] = replace(spans[-1], end=None)
    return spans


def _clipped(
    spans: Sequence[RanTables], first: float | None, last: float | None
) -> list[RanTables]:
    """The ``spans`` with time between the two in them. A stop is stamped with the last
    frame before it, so one at ``last`` has nothing of the session after it."""
    begun = [s for s in spans if s.end is None or first is None or s.end > first]
    inside = [s for s in begun if s.start is None or last is None or s.start < last]
    return inside or begun[:1]


def _stored_span(session: Path, *, live: bool) -> tuple[float | None, float | None]:
    if live:
        first = session_first_sample(session)
        return (None if first is None else first.timestamp()), None
    stored = engine_running(session)
    return stored.first, stored.last


def ran_with_the_engine(session: Path, *, restart_loads_flash: RestartRule) -> list[RanTables]:
    """:func:`ran_tables` less the stretches in which the engine never ran: with the key
    off no table is used. The rest is exact, seconds included. All of them when no stored
    rpm shows the engine running."""
    spans = ran_tables(session, restart_loads_flash=restart_loads_flash)
    if len({s.state for s in spans}) < 2:
        return spans
    stored = engine_running(Path(session))
    kept = _merged([s for s in spans if stored.seconds_in(s.start, s.end) is not None])
    if not kept:
        return spans
    kept[0] = replace(kept[0], start=None)
    kept[-1] = replace(kept[-1], end=None)
    return kept


# --- the session's tune ------------------------------------------------------------------


def with_ran(revision: str, table_id: str) -> str:
    """The name of a tune changed in RAM: the flashed revision and the tables that
    replaced its own. No flash history knows it, so nothing credits it to the flash."""
    return f"{revision}+{table_id}"


_MIXED = "ram-mixed-"


def is_mixed_tune(revision: str) -> bool:
    """Whether ``revision`` names a session that ran several tunes, so no tune."""
    return f"+{_MIXED}" in revision


def session_tune(revision: str, session: Path, *, restart_loads_flash: RestartRule) -> str | None:
    """The tune ``session``'s engine ran on, when ``revision`` was flashed.

    ``revision`` itself, or the name of the tables that replaced its own
    (:func:`with_ran`). ``None``: for some of the time, nobody knows. A session that ran
    several gets a name no other session has, since it is not one tune."""
    spans = ran_tables(session, restart_loads_flash=restart_loads_flash)
    states = {s.state for s in spans}
    if len(states) > 1:
        spans = _naming(Path(session), spans)
        states = {s.state for s in spans}
    if UNKNOWN in states:
        return None
    if len(states) > 1:
        first, _last = _stored_span(Path(session), live=False)
        when = [(s.state, _micros(first if s.start is None else s.start)) for s in spans]
        digest = sha256(json.dumps([_micros(first), when]).encode()).hexdigest()
        return with_ran(revision, f"{_MIXED}{digest[:8]}")
    (state,) = states or {FLASHED}
    return revision if state == FLASHED else with_ran(revision, state)


def _micros(at: float | None) -> int | None:
    return None if at is None else round(at * 1e6)


def _naming(session: Path, spans: Sequence[RanTables]) -> list[RanTables]:
    """The ``spans`` of the tables the engine ran for :data:`NAMING_MIN_ENGINE_SECONDS`;
    when none did, of all it ran. With no rpm stored, or an engine that never ran, all the
    time counts."""
    stored = engine_running(session)
    seconds = [stored.seconds_in(s.start, s.end) for s in spans]
    if all(spent is None for spent in seconds):
        if stored.first is None or stored.last is None:
            return list(spans)
        first, last = stored.first, stored.last
        seconds = [
            (last if s.end is None else s.end) - (first if s.start is None else s.start)
            for s in spans
        ]
    ran: dict[str, float] = {}
    for span, spent in zip(spans, seconds, strict=True):
        if spent is not None:
            ran[span.state] = ran.get(span.state, 0.0) + spent
    enough = {state for state, spent in ran.items() if spent >= NAMING_MIN_ENGINE_SECONDS}
    names = enough or set(ran)
    return [s for s in spans if s.state in names]


# --- by the moment -----------------------------------------------------------------------


@dataclass(frozen=True)
class TablesOverTime:
    """What ran at any moment, without the tables themselves."""

    #: When each stretch began, microseconds, rising; the first is open.
    starts: np.ndarray[Any, Any]
    #: :attr:`RanTables.state` of each.
    states: np.ndarray[Any, Any]

    @classmethod
    def of(cls, spans: Sequence[RanTables]) -> TablesOverTime:
        states = np.array([s.state for s in spans], dtype=object)
        starts = [_micros(s.start) for s in spans]
        lowest = np.iinfo(np.int64).min
        return cls(np.array([lowest if s is None else s for s in starts], np.int64), states)

    @property
    def always_flashed(self) -> bool:
        return bool((self.states == FLASHED).all())

    def rename(self, names: pd.Series, stamps: pd.Series) -> pd.Series:
        """``names`` (a revision per row, stamped UTC ``stamps``) as each row ran it:
        renamed for tables changed in RAM (:func:`with_ran`), ``None`` where nobody
        knows."""
        if self.always_flashed or names.empty:
            return names
        present = (stamps.notna() & names.notna()).to_numpy()
        edges = self.starts  # the first is open, so every instant is in a stretch
        at = np.searchsorted(edges, _micros_of(stamps[present]), side="right") - 1
        states = np.full(len(names), FLASHED, dtype=object)
        states[present] = self.states[at]
        rows = np.flatnonzero(states != FLASHED)
        if not len(rows):
            return names
        out = names.to_numpy(dtype=object, copy=True)
        out[rows] = [
            None if state == UNKNOWN else with_ran(str(name), str(state))
            for name, state in zip(out[rows], states[rows], strict=True)
        ]
        return pd.Series(out, index=names.index, dtype=object)


def _micros_of(stamps: pd.Series) -> np.ndarray[Any, Any]:
    index = pd.DatetimeIndex(pd.to_datetime(stamps, utc=True)).tz_localize(None)
    return index.to_numpy(dtype="datetime64[us]").astype(np.int64)


def vehicle_tables(record: Path, *, restart_loads_flash: RestartRule) -> TablesOverTime:
    """The vehicle's own record (every session's rows, one file). Before its first row
    nothing had changed the flashed tables."""
    _, spans = _spans(record, restart_loads_flash)
    if spans:
        spans.insert(0, RanTables(None, spans[0].start, None, None, None))
    return TablesOverTime.of(_merged(spans))


__all__ = [
    "FLASHED",
    "NAMING_MIN_ENGINE_SECONDS",
    "RAM_TABLE_RECORD",
    "UNKNOWN",
    "RanTables",
    "RestartRule",
    "TablesOverTime",
    "is_mixed_tune",
    "ran_tables",
    "ran_with_the_engine",
    "session_tune",
    "vehicle_tables",
    "with_ran",
]
