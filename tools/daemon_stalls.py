"""Count the daemon's stalls in stored sessions, the same way every time (H10.4).

Run on the laptop against pulled sessions (never on the Pi while it collects)::

    .venv/bin/python -m tools.daemon_stalls \\
        ~/canary-data/sessions/nissan-xterra-2008/_capture-tuning-2026-12-2[678]*

To see which stalls were garbage collections, save the Pi's ``/status`` at the
end of the drive and add ``--status status.json``. What counts as a stall:
:mod:`src.analysis.daemon_stalls`.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np

from src.analysis.daemon_stalls import (
    DEFAULT_CHANNEL,
    Stall,
    StallReport,
    StallsRefusedError,
    match_pauses,
    measure,
)

#: Sessions read at once: each holds one session's CAN rows in memory.
WORKERS = 4


def _measure(session_dir: Path, *, channel: str) -> StallReport | str:
    try:
        return measure(session_dir, channel=channel)
    except (StallsRefusedError, FileNotFoundError) as exc:
        return str(exc)


def _line(name: str, stalls: Sequence[Stall], hours: float) -> str:
    lengths = [stall.ms for stall in stalls]
    typical = f"{np.median(lengths):5.0f} {max(lengths):6.0f}" if lengths else "    -      -"
    over_200 = sum(ms > 200 for ms in lengths)
    rate = len(stalls) / hours
    return f"{name:44} {hours * 60:5.0f} {len(stalls):6} {rate:6.1f} {over_200:6} {typical}"


def _silence(silent: float | None, seconds: float) -> str:
    return "  no CAN" if silent is None else f"{silent:6.1f} s ({100 * silent / seconds:.2f} %)"


def format_reports(reports: Sequence[StallReport]) -> str:
    rows = [
        f"{'session':44} {'min':>5} {'stalls':>6} {'per h':>6} {'>200ms':>6} "
        f"{'p50':>5} {'max':>6}  CAN silent"
    ]
    for report in reports:
        line = _line(report.session, report.stalls, report.span_seconds / 3600.0)
        note = f"  [{report.long_holes} holes of 1 s or more]" if report.long_holes else ""
        rows.append(f"{line}  {_silence(report.can_silent_seconds, report.span_seconds)}{note}")
    if len(reports) > 1:
        seconds = sum(report.span_seconds for report in reports)
        stalls = [stall for report in reports for stall in report.stalls]
        silences = [r.can_silent_seconds for r in reports if r.can_silent_seconds is not None]
        total = sum(silences) if len(silences) == len(reports) else None
        rows.append(f"{_line('all', stalls, seconds / 3600.0)}  {_silence(total, seconds)}")
    return "\n".join(rows)


def format_match(reports: Sequence[StallReport], pauses: Sequence[dict[str, Any]]) -> str:
    match = match_pauses([stall for report in reports for stall in report.stalls], pauses)
    rows = [
        f"garbage collections: explain {len(match.explained)} stalls, "
        f"not {len(match.unexplained)}; {match.before_the_record} were before the record began"
    ]
    for stall in match.unexplained[:20]:
        began = datetime.fromtimestamp(stall.start, UTC).isoformat(timespec="milliseconds")
        rows.append(f"  unexplained: {began}  {stall.ms:.0f} ms")
    return "\n".join(rows)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser("daemon_stalls", description=__doc__.splitlines()[0])
    parser.add_argument("sessions", type=Path, nargs="+", help="pulled session directories")
    parser.add_argument(
        "--channel", default=DEFAULT_CHANNEL, help="an evenly recorded channel, 50 Hz or faster"
    )
    parser.add_argument("--status", type=Path, help="a saved /status, to match its gc.long_pauses")
    args = parser.parse_args(argv)

    pauses: list[dict[str, Any]] | None = None
    if args.status is not None:
        block = json.loads(args.status.read_text(encoding="utf-8")).get("gc")
        if block is None or "long_pauses" not in block:
            print(
                f"refused: {args.status} has no gc.long_pauses (use the full view)", file=sys.stderr
            )
            return 2
        pauses = block["long_pauses"]

    work = partial(_measure, channel=args.channel)
    if len(args.sessions) == 1:
        results = [work(args.sessions[0])]
    else:
        with ProcessPoolExecutor(min(WORKERS, len(args.sessions))) as pool:
            results = list(pool.map(work, args.sessions))
    for refusal in (result for result in results if isinstance(result, str)):
        print(f"refused: {refusal}", file=sys.stderr)
    reports = [result for result in results if isinstance(result, StallReport)]
    if not reports:
        return 2
    print(format_reports(reports))
    if pauses is not None:
        print(format_match(reports, pauses))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
