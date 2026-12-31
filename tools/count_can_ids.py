"""Which arbitration ids a vehicle's stored sessions hold, and which of them
``can_ids.yaml`` does not list yet (H10.12).

CANary sends on a vehicle's bus only an id that nothing there uses, and only on a
vehicle whose recordings have been counted. For a new one, record a drive and::

    .venv/bin/python -m tools.count_can_ids ~/canary-data/sessions/<vehicle> \\
        --known data/platforms/nissan-xterra-n50/can_ids.yaml

Put each id marked NEW in the file and the vehicle's profile name under
``counted_on``. It reads every directory with Parquet files below the ones given.
Not for a Pi that is collecting: copy the sessions to a laptop first.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from src.vehicle.measurement_feed import VehicleCanIds
from src.yaml_load import load_yaml

_QUERY = """
select channel, count(*), metadata_json like '%"frame_kind"%"error"%' as is_error
from read_parquet(?, union_by_name=true) where source = 'can' group by all
"""


@dataclass
class IdCounts:
    recordings: int = 0
    #: ``(id, is an error frame)`` -> rows, and -> recordings that have it.
    rows: Counter[tuple[int, bool]] = field(default_factory=Counter)
    seen_in: Counter[tuple[int, bool]] = field(default_factory=Counter)
    unreadable: list[str] = field(default_factory=list)


def count(roots: Sequence[Path]) -> IdCounts:
    counts = IdCounts()
    directories = {path.parent for root in roots for path in root.rglob("*.parquet")}
    with duckdb.connect() as connection:
        connection.execute("set enable_progress_bar = false")
        for directory in sorted(directories):
            try:
                found = connection.execute(_QUERY, [str(directory / "*.parquet")]).fetchall()
            except duckdb.Error as exc:
                counts.unreadable.append(f"{directory}: {str(exc).splitlines()[0]}")
                continue
            counts.recordings += bool(found)
            for channel, rows, is_error in found:
                key = int(channel, 16), bool(is_error)
                counts.rows[key] += rows
                counts.seen_in[key] += 1
    return counts


def report(counts: IdCounts, known: VehicleCanIds | None) -> str:
    listed = known.known() if known is not None else frozenset()
    lines = [f"{sum(counts.rows.values()):,} CAN rows in {counts.recordings} recordings"]
    for key, rows in sorted(counts.rows.items()):
        can_id, is_error = key
        note = "error frame" if is_error else "" if can_id in listed else "NEW"
        lines.append(f"0x{can_id:03X} {rows:>12,} in {counts.seen_in[key]:>4}  {note}".rstrip())
    lines += [f"not read: {why}" for why in counts.unreadable]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("sessions", type=Path, nargs="+")
    parser.add_argument("--known", type=Path, help="a can_ids.yaml to compare with")
    args = parser.parse_args(argv)
    known = args.known and VehicleCanIds.model_validate(load_yaml(args.known.read_text()))
    counts = count(args.sessions)
    if not counts.recordings:
        print("no CAN rows there", file=sys.stderr)
        return 2
    print(report(counts, known))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
