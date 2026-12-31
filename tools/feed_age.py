"""How old the measurement feed's readings are when they reach the bus (H10.13).

``canary-adc`` notes what became of every 10 ms moment while it is allowed to
send: when the ADC reading in the frame was taken (or, on a bench, made up) and
the kernel's own time for the frame being on the bus, or why there was none. This
fetches those notes and lists every moment that was due. A moment is good when a
usable reading (``measured``) under 20 ms old reached the bus. It passes when
99.9 % are good, no frame was over 50 ms old or never got through, and the next usable
reading was never more than 50 ms overdue: 60 ms from one to the next.

While the feed holds (passive mode, a flash, a quiet bus) no frame is due. When
the notes do not account for all of the time asked for, it held for most of it, or the
clock was set during the run, there is no verdict. So end the run before the key goes
off: the last frame then may honestly arrive hours late.

On a Pi, with the feed armed (``POST /control/measurement-feed``)::

    .venv/bin/python -m tools.feed_age --seconds 600 \\
        --frame data/platforms/nissan-xterra-n50/measurement_feed.yaml

It only listens: it can neither arm the feed nor delay it.

``--virtual vcan0`` needs no daemon, no ADC and no vehicle: it runs ``--program``
itself, with made-up readings, on a virtual CAN interface. Any other interface is
refused. The daemon alone decides what goes on a real bus::

    sudo ip link add vcan0 type vcan && sudo ip link set vcan0 up
    .venv/bin/python -m tools.feed_age --seconds 60 --virtual vcan0 \\
        --program rust/target/release/canary-adc \\
        --frame data/platforms/nissan-xterra-n50/measurement_feed.yaml

A virtual interface sends at once, so that run says what the program and the
kernel cost, not the bus.
"""

from __future__ import annotations

import argparse
import csv
import json
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import IntEnum
from itertools import groupby, pairwise
from pathlib import Path
from typing import Any

import numpy as np

from src.collection.acquisition_client import (
    PACKET_BYTES,
    AcquisitionError,
    Program,
    ack_request,
    parse_packet,
    subscribe_request,
)
from src.collection.measurement_feed import FeedLink, setup_text
from src.vehicle.measurement_feed import FeedFrame, FeedReader, FeedStatus
from src.yaml_load import load_yaml

#: Its records: ``Sent`` in ``feed.rs``, field by field as :class:`Sent` here.
#: ``tests/fixtures/acq_wire/feed_sent_v1.txt`` holds the two together.
PROGRAM = Program("canary-adc", struct.Struct("<qqQqIII8s"))
SENT_SOCKET = Path("/run/canary/feed-sent.sock")

WANTED_MS, WANTED_SHARE = 20.0, 0.999
NEVER_MS = 50.0
#: Listened for longer than asked, so that a frame that is waiting at the end is
#: seen to arrive or, after a second, to be given up on.
LONGER_SECONDS = 1.5


class MeasurementError(RuntimeError):
    """There is no verdict, and why."""


class Outcome(IntEnum):
    """What became of a moment."""

    ON_THE_BUS = 0
    NO_STAMP = 1
    CLOCK_SET = 2
    GIVEN_UP = 3
    REFUSED = 4
    HELD_BACK = 5
    LAPSED = 6
    HELD = 7
    ID_TAKEN = 8


#: What the report calls the ones without a frame.
WITHOUT = {
    Outcome.GIVEN_UP: "handed over and never seen on the bus",
    Outcome.REFUSED: "refused by the kernel",
    Outcome.HELD_BACK: "skipped, the frame before still waiting for the bus",
    Outcome.LAPSED: "skipped, the daemon late with its permission",
}


@dataclass(frozen=True)
class Sent:
    """One moment. ``age_ns`` and ``wait_us`` count to the kernel's stamp. At a
    moment without a frame, ``data`` is the one still waiting for the bus, if any,
    and ``wait_us`` how long it had."""

    stamp_ns: int
    #: -1: no reading in it, or no stamp.
    age_ns: int
    #: One up with every record, so a lost one shows.
    seq: int
    #: The moment's number.
    slot: int
    late_us: int
    wait_us: int
    outcome: Outcome
    data: bytes

    @classmethod
    def unpack(cls, record: tuple[Any, ...]) -> Sent:
        stamp_ns, age_ns, seq, slot, late_us, wait_us, outcome, data = record
        return cls(stamp_ns, age_ns, seq, slot, late_us, wait_us, Outcome(outcome), data)


@dataclass(frozen=True)
class Report:
    text: str
    passed: bool


def collect(path: Path, seconds: float) -> list[Sent]:
    """What became of the moments in the next ``seconds`` and a little more."""
    records: list[Sent] = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as sock:
        sock.settimeout(5.0)
        sock.connect(str(path))
        sock.sendall(subscribe_request(0.0))
        parse_packet(PROGRAM, sock.recv(PACKET_BYTES))
        deadline = time.monotonic() + seconds + LONGER_SECONDS
        while time.monotonic() < deadline:
            try:
                packet = parse_packet(PROGRAM, sock.recv(PACKET_BYTES))
            except TimeoutError:
                continue  # held: nothing is due
            records += [Sent.unpack(record) for record in packet.records]
            sock.sendall(ack_request(packet.next_seq))
    return records


def _row(name: str, ms: np.ndarray) -> str:
    p50, p99, p999 = np.percentile(ms, [50, 99, 99.9])
    return f"  {name:<34} {p50:8.3f} {p99:8.3f} {p999:8.3f} {ms.max():8.3f}"


def _complete(records: Sequence[Sent]) -> None:
    """Refuse records that leave out something a verdict would need."""
    steps = [b.seq - a.seq for a, b in pairwise(records)]
    if any(step < 1 for step in steps):
        raise MeasurementError("canary-adc started again during the run")
    if lost := sum(step - 1 for step in steps):
        raise MeasurementError(
            f"{lost} records are missing, and the late frames may be among them: run it again"
        )
    unknown = Counter(record.outcome for record in records)
    if unknown[Outcome.ID_TAKEN]:
        raise MeasurementError("another node sends the feed's id, which ended the feed")
    if count := unknown[Outcome.CLOCK_SET]:
        raise MeasurementError(
            f"the wall clock was set while {count} frames were on their way, so their ages are "
            "unknown: wait until chrony has settled (`chronyc tracking`) and run it again"
        )
    if count := unknown[Outcome.NO_STAMP]:
        raise MeasurementError(f"the kernel gave no time for {count} frames")


def _stretches(records: Sequence[Sent]) -> list[range]:
    """The moments that were due, first to last: one range between two holds.

    Out of the records alone it starts with the first and ends with the last. A
    hold is over at the next record. Any other moment in between was due, whether
    or not there is a record of it."""
    first = records[0].slot
    outcomes = {r.slot: r.outcome for r in records if r.outcome is not Outcome.HELD}
    slots = sorted(slot for slot in outcomes if slot >= first)
    holds = sorted(
        r.slot
        for r in records
        # Armed again within the same moment, it was no pause.
        if r.outcome is Outcome.HELD and r.slot not in outcomes
    )
    stretches = []
    start = first
    for hold in holds:
        if hold > start:
            stretches.append(range(start, hold))
        resumed = bisect_left(slots, hold)
        if resumed == len(slots):
            return stretches
        start = slots[resumed]
    return [*stretches, range(start, slots[-1] + 1)] if slots else stretches


def _unresolved(records: Sequence[Sent]) -> int:
    """Frames that were left waiting for the bus, with no word of what came of
    them. Only one waits at a time, so the next that is on the bus or given up is
    that one."""
    left = 0
    waiting: Sent | None = None
    for record in records:
        if record.outcome in (Outcome.ON_THE_BUS, Outcome.GIVEN_UP):
            left += waiting is not None and waiting.data != record.data
            waiting = None
        elif any(record.data):
            waiting = record
    if waiting is None:
        return left
    # A hold may never end. Otherwise it is only the end of the listening.
    return left + (waiting.outcome is Outcome.HELD or waiting.wait_us > NEVER_MS * 1e3)


def _silences(stretch: range, usable: set[int], at: dict[int, float], period: float) -> int:
    """Times in ``stretch`` that the next usable frame was over ``NEVER_MS`` overdue.

    Five moments in a row without one is that by itself, and is all there is to
    see at an edge. Fewer, and then a late frame, shows only in ``at``."""
    runs = [
        moments
        for is_usable, run in groupby(stretch, usable.__contains__)
        if not is_usable and len(moments := list(run)) * period >= NEVER_MS
    ]
    long = {moments[-1] for moments in runs}
    heard = [slot for slot in stretch if slot in usable]
    late = sum(
        at[b] - at[a] > NEVER_MS + period and long.isdisjoint(range(a, b))
        for a, b in pairwise(heard)
    )
    return len(runs) + late


def report(records: Sequence[Sent], layout: FeedFrame, seconds: float) -> Report:
    """The verdict on ``seconds``, from every moment that was due in them.
    :class:`MeasurementError` when these records cannot give one."""
    if not records or all(record.outcome is Outcome.HELD for record in records):
        raise MeasurementError(
            "no moment was due: is the feed armed, and what does it say under `holding`? "
            "(GET /control/measurement-feed)"
        )
    _complete(records)
    period = layout.frame.period_ms
    stretches = _stretches(records)
    due = [slot for stretch in stretches for slot in stretch]
    if not due:
        raise MeasurementError("no moment was due after the first record")
    covered = (max(record.slot for record in records) - records[0].slot + 1) * period / 1e3
    if covered < seconds:
        raise MeasurementError(
            f"the records cover {covered:.1f} s of {seconds:g}: the feed was disarmed, ended or "
            "was still holding, or there were none"
        )
    if (due_seconds := len(due) * period / 1e3) < seconds / 2:
        raise MeasurementError(
            f"frames were due for only {due_seconds:.1f} s of {seconds:g}: the feed held for "
            "the rest (`holding` in GET /control/measurement-feed says why)"
        )

    frames = sorted((r for r in records if r.outcome is Outcome.ON_THE_BUS), key=lambda r: r.slot)
    status = {frame.slot: layout.read(_data(frame, layout)).status for frame in frames}
    kinds = Counter(status.values())
    if kinds["synthetic"] and len(kinds) > 1:
        raise MeasurementError(f"made-up and real readings in one run: {dict(kinds)}")
    wanted: FeedStatus = "synthetic" if kinds["synthetic"] else "measured"

    # When each frame reached the bus and how old its reading was then, both in ms.
    # The times are the monotonic clock's, up to a constant.
    at = {f.slot: f.slot * period + (f.late_us + f.wait_us) / 1e3 for f in frames}
    age = {f.slot: f.age_ns / 1e6 for f in frames if f.age_ns >= 0}
    usable = {slot for slot in age if status[slot] == wanted and age[slot] <= NEVER_MS}
    good = sum(slot in usable and age[slot] < WANTED_MS for slot in due)
    silences = sum(_silences(stretch, usable, at, period) for stretch in stretches)

    known = {record.slot: record.outcome for record in records}
    without = Counter(known[slot] for slot in due if known.get(slot) in WITHOUT)
    absent = [slot for slot in due if slot not in known]
    unresolved = _unresolved(records)
    given_up = sum(record.outcome is Outcome.GIVEN_UP for record in records)
    over = sum(value > NEVER_MS for value in age.values()) + given_up + unresolved
    passed = good >= WANTED_SHARE * len(due) and over == 0 and silences == 0

    reader = FeedReader(layout, wanted=wanted)
    heard = sorted(frames, key=lambda frame: at[frame.slot])
    used = sum(reader.take(_data(f, layout), at[f.slot] / 1e3) is not None for f in heard)
    source = "made-up readings" if kinds["synthetic"] else "ADC readings"
    lines = [
        f"{len(due)} moments of {period:g} ms were due in {covered:.1f} s, "
        f"{len(frames)} frames, {source}: "
        + (", ".join(f"{count} {name}" for name, count in sorted(kinds.items())) or "none"),
        f"  {'ms':<34} {'p50':>8} {'p99':>8} {'p99.9':>8} {'max':>8}",
    ]
    intervals = [
        abs(at[slot + 1] - at[slot] - period)
        for stretch in stretches
        for slot in stretch
        if slot in at and slot + 1 in stretch and slot + 1 in at
    ]
    for name, values in (
        ("reading to frame on the bus", list(age.values())),
        ("  its moment to the kernel", [f.late_us / 1e3 for f in frames]),
        ("  the kernel to the bus", [f.wait_us / 1e3 for f in frames]),
        (f"interval, off {period:g} ms by", intervals),
    ):
        if values:
            lines.append(_row(name, np.array(values)))
    lines += [f"  {count} {WITHOUT[outcome]}" for outcome, count in sorted(without.items())]
    if absent:
        lines.append(f"  {len(absent)} skipped, the sending thread late")
    if unresolved:
        lines.append(f"  {unresolved} frames still waiting for the bus when last heard of")
    if pauses := len(stretches) - 1:
        lines.append(f"  {pauses} holds, in which nothing was due")
    if missing := len(frames) - len(age):
        lines.append(f"  {missing} frames held no reading")
    lines += [
        f"  a listener that follows the rules uses {used} of the frames",
        f"{'PASS' if passed else 'FAIL'}: at {100 * good / len(due):.3f} % of the moments a "
        f"usable reading under {WANTED_MS:g} ms old reached the bus (wanted "
        f"{100 * WANTED_SHARE:g} %); {over} frames over {NEVER_MS:g} ms or lost, {silences} "
        f"times the next was over {NEVER_MS:g} ms overdue (wanted none)",
    ]
    if len(due) < 10_000:
        lines.append(f"  only {len(due)} moments: 99.9 % of that is little evidence")
    return Report("\n".join(lines), passed)


def _data(frame: Sent, layout: FeedFrame) -> bytes:
    return frame.data[: layout.frame.length]


def virtual_kind(interface: str) -> str | None:
    """``vcan`` or ``vxcan`` when ``interface`` is one, else ``None``."""
    shown = subprocess.run(
        ["ip", "-json", "-details", "link", "show", "dev", interface],
        capture_output=True,
        text=True,
        check=False,
    )
    if shown.returncode != 0:
        raise MeasurementError(shown.stderr.strip() or f"no interface {interface}")
    [link] = json.loads(shown.stdout)
    kind = link.get("linkinfo", {}).get("info_kind")
    return kind if kind in ("vcan", "vxcan") else None


@contextmanager
def virtual_feed(program: Path, interface: str, layout: FeedFrame) -> Iterator[Path]:
    """``program`` sending made-up readings on a virtual ``interface``; yields
    where its frames can be fetched."""
    if virtual_kind(interface) is None:
        raise MeasurementError(f"{interface} is not a virtual CAN interface")
    with tempfile.TemporaryDirectory(prefix="feed-age-") as directory:
        feed, sent = Path(directory) / "feed.sock", Path(directory) / "sent.sock"
        sockets = ("--socket", f"{directory}/adc.sock", "--feed-socket", f"{feed}")
        process = subprocess.Popen([str(program), *sockets, "--sent-socket", str(sent)])
        try:
            deadline = time.monotonic() + 5
            while not (feed.exists() and sent.exists()):
                if process.poll() is not None or time.monotonic() > deadline:
                    raise MeasurementError(f"{program} did not start")
                time.sleep(0.01)
            yield from _allowed(FeedLink(feed, setup_text(layout, interface, None)), sent)
        finally:
            process.terminate()
            process.wait(timeout=5)


def _allowed(link: FeedLink, sent: Path) -> Iterator[Path]:
    done = threading.Event()

    def renew() -> None:
        while not done.wait(0.05):
            link.permit(0.5, None)

    thread = threading.Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield sent
    finally:
        done.set()
        thread.join()
        link.end()


def _write(path: Path, records: Sequence[Sent]) -> None:
    with path.open("w", newline="") as file:
        rows = csv.writer(file)
        rows.writerow(["slot", "outcome", "stamp_ns", "age_ms", "late_ms", "wait_ms", "data"])
        for r in records:
            age = r.age_ns / 1e6 if r.age_ns >= 0 else ""
            waits = (r.late_us / 1e3, r.wait_us / 1e3)
            rows.writerow([r.slot, r.outcome.name, r.stamp_ns, age, *waits, r.data.hex()])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--sent-socket", type=Path, default=SENT_SOCKET)
    parser.add_argument("--csv", type=Path, help="write one row per moment here")
    parser.add_argument(
        "--frame",
        type=Path,
        required=True,
        help="the vehicle's measurement_feed.yaml, which says how to read the frames",
    )
    parser.add_argument("--virtual", metavar="VCAN", help="run --program on this vcan interface")
    parser.add_argument("--program", type=Path, help="the canary-adc to run with --virtual")
    args = parser.parse_args(argv)
    if (args.virtual is None) != (args.program is None):
        parser.error("--virtual and --program go together")
    layout = FeedFrame.model_validate(load_yaml(args.frame.read_text()))
    try:
        if args.virtual is None:
            records = collect(args.sent_socket, args.seconds)
        else:
            with virtual_feed(args.program, args.virtual, layout) as sent:
                records = collect(sent, args.seconds)
        if args.csv is not None:
            _write(args.csv, records)
        result = report(records, layout, args.seconds)
    except (MeasurementError, AcquisitionError, OSError) as exc:
        print(f"NO VERDICT: {exc}", file=sys.stderr)
        return 2
    print(result.text)
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
