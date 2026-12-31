"""CANary's own code in the ECM, run as compiled (W12.B).

Every test runs ``firmware/ecm-ram-tables/receiver.bin`` in the SH-2 interpreter. Most use
a made-up image, so they run anywhere; the last group sends requests through Nissan's own
dispatcher and skips where the operator's ROMs are absent.
"""

from __future__ import annotations

import dataclasses
import itertools
import random
import shutil
import struct
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from src.analysis.canary_program import (
    BOOT,
    build_image,
    with_receiver,
)
from src.analysis.ecm_receiver import MAGIC, ReceiverError
from src.analysis.ram_tables import (
    RamTableRefusalError,
    _check_limits,
    plan_table_change,
    value_mask,
)
from src.analysis.rom_map import DTYPE_BYTES
from tests.receiver_builders import (
    BAD_LENGTH,
    BAD_SUM,
    BEGIN,
    CODE,
    ECM_LAYOUT,
    ECM_LIMITS,
    FLASHED,
    HOMES,
    LIMITS,
    MESSAGE,
    NO_SUBFUNCTION,
    NOT_BEGUN,
    NOT_PARKED,
    OUT_OF_RANGE,
    RECIPE,
    ROM_MAP,
    SOURCE,
    STAGE,
    STATUS,
    TABLES,
    USE,
    Ecm,
    R,
    base_image,
    checksum,
    flashed_window,
    lean_inputs,
    offset_of,
    patched,
)
from tests.rom_fixtures import bench_conversion_tune, bench_ecu_image, operator_image
from tests.sh2_interpreter import Sh2


@pytest.fixture(scope="module")
def image() -> bytes:
    return patched(base_image())


@pytest.fixture
def ecm(image: bytes) -> Ecm:
    return Ecm(image)


# --- start-up --------------------------------------------------------------------------


def test_start_up_loads_every_table_then_runs_what_it_displaced(ecm: Ecm, image: bytes) -> None:
    assert ecm.live == flashed_window(image)
    assert ecm.next_called == 1


def test_a_restart_always_returns_to_the_flashed_tables(ecm: Ecm, image: bytes) -> None:
    """RAM outlives this ECM's resets, so whatever is in it must not matter."""
    assert isinstance(ecm.change({offset_of("fuel_targets", 5): 150}), bytes)
    assert ecm.live != flashed_window(image)
    ecm.start()
    assert ecm.live == flashed_window(image)
    status = ecm.send(STATUS)
    assert isinstance(status, bytes)
    assert status[7] == 0, "nothing is staged after a restart"


def test_every_moved_pointer_reads_its_live_table(image: bytes) -> None:
    for table in R.tables:
        for at in table.pointers:
            assert struct.unpack_from(">I", image, at)[0] == R.live + table.offset


# --- a change --------------------------------------------------------------------------


def test_a_change_goes_live_whole_and_only_where_asked(ecm: Ecm) -> None:
    before = ecm.live
    at = offset_of("fuel_targets", 5)
    reply = ecm.change({at: before[at] + 3})
    assert reply == bytes([USE]) + checksum(ecm.live)
    assert [k for k in range(R.size) if ecm.live[k] != before[k]] == [at]
    assert ecm.live[at] == before[at] + 3


def test_nothing_is_live_until_it_is_used(ecm: Ecm) -> None:
    """The cable pulled halfway: the engine keeps running the table it had."""
    before = ecm.live
    ecm.send(BEGIN)
    assert isinstance(ecm.stage(offset_of("fuel_targets", 5), b"\x93\x94"), bytes)
    assert ecm.ram(R.staged) != before
    assert ecm.live == before


def test_a_message_can_carry_many_cells(ecm: Ecm) -> None:
    ecm.send(BEGIN)
    row = bytes(cell + 1 for cell in ecm.live[0:32])
    assert ecm.stage(0, row) == bytes([STAGE, 0, 0])
    assert isinstance(ecm.send(USE, checksum(ecm.ram(R.staged))), bytes)
    assert ecm.live[0:32] == row


def test_going_back_to_flash_needs_no_restart(ecm: Ecm, image: bytes) -> None:
    ecm.change({offset_of("fuel_targets", 5): 150})
    changed = ecm.live
    assert ecm.send(FLASHED) == bytes([FLASHED]) + checksum(flashed_window(image))
    assert ecm.live == changed, "staged only: it goes live the way everything else does"
    assert isinstance(ecm.use(), bytes)
    assert ecm.live == flashed_window(image)


def test_the_status_says_what_is_running(ecm: Ecm) -> None:
    ecm.change({offset_of("fuel_targets", 5): 150})
    ecm.send(BEGIN)
    status = ecm.send(STATUS)
    assert isinstance(status, bytes)
    magic, version, staging, parked, changes, refused_at = struct.unpack(">IHBBHH", status[1:13])
    assert (magic, version, staging, parked, changes) == (MAGIC, R.version, 1, 1, 1)
    assert refused_at == 0xFFFF
    assert status[13:17] == checksum(ecm.live)
    assert status[17:] == checksum(ecm.ram(R.staged))


# --- what it refuses -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rpm", "km_h", "allowed"),
    [(0, 0, True), (1200, 0, True), (1225, 0, False), (650, 2, False), (3000, 60, False)],
)
def test_it_only_changes_tables_on_a_parked_vehicle(
    ecm: Ecm, rpm: float, km_h: int, allowed: bool
) -> None:
    before = ecm.live
    ecm.send(BEGIN)
    ecm.stage(5, bytes([before[5] + 1]))
    ecm.set(rpm=rpm, km_h=km_h)
    used = ecm.send(USE, checksum(ecm.ram(R.staged)))
    assert isinstance(used, bytes) if allowed else used == NOT_PARKED
    assert (ecm.live != before) == allowed


def test_a_wrong_sum_or_no_begin_changes_nothing(ecm: Ecm) -> None:
    before = ecm.live
    assert ecm.stage(0, b"\x90") == NOT_BEGUN
    assert ecm.send(USE, checksum(ecm.ram(R.staged))) == NOT_BEGUN
    ecm.send(BEGIN)
    ecm.stage(5, bytes([before[5] + 1]))
    assert ecm.send(USE, checksum(before)) == BAD_SUM
    assert ecm.live == before


def test_the_same_change_cannot_be_used_twice(ecm: Ecm) -> None:
    ecm.change({5: ecm.live[5] + 1})
    assert ecm.send(USE, checksum(ecm.ram(R.staged))) == NOT_BEGUN


@pytest.mark.parametrize(
    ("offset", "size"),
    # Gaps, runs over an end, and half of a two-byte cell.
    [
        *((0x044, 1), (0x07F, 1), (0x500, 1), (0xFFFF, 1)),
        *((0x03F, 2), (0x043, 2), (0x3FF, 2), (0x0FF, 2), (0x4FF, 2)),
        *((0x040, 1), (0x041, 1), (0x080, 1), (0x081, 2)),
    ],
)
def test_it_writes_nothing_outside_its_tables(ecm: Ecm, offset: int, size: int) -> None:
    ecm.send(BEGIN)
    staged = ecm.ram(R.staged)
    assert ecm.stage(offset, b"\x80" * size) == OUT_OF_RANGE
    assert ecm.ram(R.staged) == staged


@pytest.mark.parametrize(
    ("body", "refusal"),
    [
        (b"", BAD_LENGTH),
        (b"\x00", NO_SUBFUNCTION),
        (b"\x06", NO_SUBFUNCTION),
        (b"\x01\x00", BAD_LENGTH),
        (b"\x02\x00", BAD_LENGTH),
        (b"\x03\x00\x05", BAD_LENGTH),
        (b"\x03\x01\x00" + bytes(65), BAD_LENGTH),
        (b"\x04\x00\x00\x00", BAD_LENGTH),
        (b"\x05\x00", BAD_LENGTH),
    ],
)
def test_malformed_requests_are_refused(ecm: Ecm, body: bytes, refusal: int) -> None:
    before = ecm.live
    assert ecm.send(body) == refusal
    assert ecm.live == before


def test_no_request_writes_outside_the_receivers_own_ram(ecm: Ecm) -> None:
    """Random requests, moving and parked: only its buffers, state, message and stack."""
    rng = random.Random(21)  # noqa: S311
    own = {*range(R.state, R.state + 0x20), *range(R.live, R.staged + R.size)}
    own |= {*range(MESSAGE, MESSAGE + 64), *range(0xFFFF7E00, 0xFFFF8000)}
    for _ in range(40):
        ecm.set(rpm=rng.choice((0, 650, 4000)), km_h=rng.choice((0, 50)))
        ecm.send(rng.randrange(7), rng.randbytes(rng.randrange(12)))
        assert {at for at, _ in ecm.cpu.writes} <= own


# --- the ECM's limits ------------------------------------------------------------------


@pytest.mark.parametrize("table", [t.id for t in R.tables])
def test_the_ecm_allows_exactly_what_its_limits_say(ecm: Ecm, image: bytes, table: str) -> None:
    """The planner's own check, given the ECM's limits, is what the compiled code does."""
    limits = next(t for t in ECM_LIMITS.tables if t.table == table)
    width = DTYPE_BYTES[TABLES[table].dtype]
    # A cell in the middle: the first is zero in one table and nothing can move it.
    at = TABLES[table].size // width // 2 * width
    home = HOMES[table][0] + at
    was = int.from_bytes(image[home : home + width], "big")
    mask = value_mask(TABLES[table])
    value = was & mask
    down, up = limits.reach(value)
    furthest = (value - down, value + up)
    edges = (limits.minimum, limits.maximum, value, *furthest)
    near = {e + d for e in edges for d in (-1, 0, 1)} | {0, mask}
    # Each with the flashed cell's flag bits, and with one of them flipped.
    flags = was & ~mask
    values = {v | flags for v in near if 0 <= v <= mask}
    values |= {(was & mask) | flags ^ (0x80 & ~mask)}
    taken = []
    ecm.send(BEGIN)
    for value in sorted(values):
        staged = ecm.stage(offset_of(table, at), value.to_bytes(width, "big"))
        try:
            _check_limits(table, limits, mask, was, value)
            allowed = True
        except RamTableRefusalError:
            allowed = value == was
        assert isinstance(staged, bytes) if allowed else staged == OUT_OF_RANGE, value
        taken.append(allowed)
    assert any(taken)
    assert not all(taken)


@pytest.mark.parametrize("table", [t.id for t in R.tables])
def test_the_ecm_takes_every_cell_canary_may_send(ecm: Ecm, image: bytes, table: str) -> None:
    """At the ends of CANary's own reach, on every cell of the table."""
    limits = next(t for t in LIMITS.tables if t.table == table)
    width = DTYPE_BYTES[TABLES[table].dtype]
    mask = value_mask(TABLES[table])
    home, size = HOMES[table][0], TABLES[table].size
    ends = (bytearray(), bytearray())
    for at in range(home, home + size, width):
        raw = int.from_bytes(image[at : at + width], "big")
        value = raw & mask
        down, up = limits.reach(value)
        low, high = max(limits.minimum, value - down), min(limits.maximum, value + up)
        for end, to in zip(ends, (low, high), strict=True):
            end += (raw & ~mask | to).to_bytes(width, "big")
    for end in ends:
        ecm.send(BEGIN)
        for at in range(0, size, 32):
            assert isinstance(ecm.stage(offset_of(table, at), bytes(end[at : at + 32])), bytes)


def test_small_steps_cannot_add_up_past_the_limit(ecm: Ecm) -> None:
    at = offset_of("fuel_compensation")
    limit = next(t for t in ECM_LIMITS.tables if t.table == "fuel_compensation")
    start = ecm.live[at]
    steps = 0
    while isinstance(ecm.change({at: ecm.live[at] + 1}), bytes):
        steps += 1
    assert ecm.live[at] == min(start + limit.max_increase, limit.maximum)
    assert steps > 1


def test_one_bad_cell_refuses_its_whole_message_and_is_named(ecm: Ecm) -> None:
    ecm.send(BEGIN)
    before = ecm.ram(R.staged)
    at = offset_of("fuel_compensation", 16)
    row = bytearray(cell + 1 for cell in before[at : at + 16])
    row[9] = 200
    assert ecm.stage(at, bytes(row)) == OUT_OF_RANGE
    assert ecm.ram(R.staged) == before
    status = ecm.send(STATUS)
    assert isinstance(status, bytes)
    assert struct.unpack(">H", status[11:13])[0] == at + 9


def _staged_words(ecm: Ecm, table: str, cells: dict[int, int]) -> bytes | int:
    """Stage two-byte cells of ``table`` and use them."""
    ecm.send(BEGIN)
    for cell, raw in cells.items():
        staged = ecm.stage(offset_of(table, 2 * cell), raw.to_bytes(2, "big"))
        assert isinstance(staged, bytes), (cell, raw)
    return ecm.use()


def test_a_curve_that_would_fall_is_not_used(ecm: Ecm, image: bytes) -> None:
    curve = "maf_transfer_curve"
    home = HOMES[curve][0]
    was = struct.unpack(">64H", image[home : home + 128])
    before = ecm.live
    # Inside its own step, and below the cell before it: the top of the curve is flat enough.
    raised, lowered = was[62] * 1075 // 1024, was[63] * 1005 // 1024
    assert raised > lowered
    assert _staged_words(ecm, curve, {62: min(raised, 62_215), 63: lowered}) == OUT_OF_RANGE
    status = ecm.send(STATUS)
    assert isinstance(status, bytes)
    assert struct.unpack(">H", status[11:13])[0] == offset_of(curve, 126), "it names the cell"
    assert ecm.live == before
    assert isinstance(_staged_words(ecm, curve, {62: was[62] + 5, 63: was[63]}), bytes)


def test_the_ecm_and_the_planner_agree_on_whole_curves(image: bytes) -> None:
    """Random MAF curves: with the ECM's limits, the planner takes what the ECM would run."""
    rng = random.Random(5)  # noqa: S311
    at = offset_of("maf_transfer_curve")
    flashed = flashed_window(image)
    was = struct.unpack(">64H", flashed[at : at + 128])
    verdicts = []
    for trial in range(60):
        curve = list(was)
        for cell in rng.sample(range(64), 1 + trial % 4):
            curve[cell] = min(0xFFFF, round(was[cell] * rng.uniform(0.956, 1.11)))
        target = flashed[:at] + struct.pack(">64H", *curve) + flashed[at + 128 :]
        if target == flashed:
            continue
        ecm = Ecm(image)
        ecm.send(BEGIN)
        halves = [(at + k, target[at + k : at + k + 64]) for k in (0, 64)]
        taken = all(isinstance(ecm.stage(*half), bytes) for half in halves)
        taken = taken and isinstance(ecm.use(), bytes)
        try:
            plan_table_change(
                layout=ECM_LAYOUT,
                flashed=flashed,
                live=flashed,
                target=target,
                lean_inputs=lean_inputs(image),
            )
            planned = True
        except RamTableRefusalError:
            planned = False
        assert planned == taken, curve
        verdicts.append(taken)
    assert 5 < sum(verdicts) < len(verdicts) - 5


def test_a_flashed_curve_that_falls_does_not_block_other_changes() -> None:
    """A tune with a dip can still be left, and gone back to."""
    base = bytearray(base_image())
    home = HOMES["maf_transfer_curve"][0]
    struct.pack_into(">H", base, home + 60, 100)
    ecm = Ecm(patched(bytes(base)))
    assert isinstance(ecm.change({5: ecm.live[5] + 1}), bytes)
    assert ecm.send(FLASHED) != NOT_BEGUN
    assert isinstance(ecm.use(), bytes)
    # Its neighbor moved, the dip is the change's own.
    assert _staged_words(ecm, "maf_transfer_curve", {30: 101}) == OUT_OF_RANGE


def test_two_changed_words_do_not_cancel_in_the_sum(ecm: Ecm) -> None:
    """Version 1's sum kept a change in a word's top byte in the top byte (W12.B8)."""
    rng = random.Random(8)  # noqa: S311
    window = bytearray(ecm.live)
    plain, seen = checksum(bytes(window)), set()
    for _ in range(3000):
        changed = bytearray(window)
        for at in (0x100 + 4 * rng.randrange(64), 0x200 + 4 * rng.randrange(64)):
            changed[at] ^= rng.randrange(1, 256)
        seen.add(checksum(bytes(changed)))
        assert checksum(bytes(changed)) != plain
    assert len({total[1:] for total in seen}) > 2900, "the lower bytes change too"


# --- time ------------------------------------------------------------------------------


def test_no_request_holds_up_the_1_ms_task(ecm: Ecm) -> None:
    """The factory program calls the service from its 1 ms task. The chip runs at most one
    instruction a cycle at 80 MHz, so 10,000 is an eighth of that task's whole time."""
    ecm.send(BEGIN)
    row = ecm.live[offset_of("timing_trim_a") :][:64]
    requests: dict[str, Callable[[], bytes | int]] = {
        "status": lambda: ecm.send(STATUS),
        "begin": lambda: ecm.send(BEGIN),
        "stage": lambda: ecm.stage(offset_of("timing_trim_a"), bytes(c + 1 for c in row)),
        "use": ecm.use,
        "flashed": lambda: ecm.send(FLASHED),
    }
    for name, request in requests.items():
        ecm.cpu.executed = 0
        assert isinstance(request(), bytes), name
        assert 0 < ecm.cpu.executed < 10_000, (name, ecm.cpu.executed)


# --- putting it in an image ------------------------------------------------------------


def test_an_image_that_is_not_the_factory_program_is_refused() -> None:
    base = base_image()
    for at in (R.start_up_hook.address, R.service.entry + 12, R.service.map_byte, R.code):
        other = bytearray(base)
        other[at] ^= 0x01
        with pytest.raises(ReceiverError) as refused:
            patched(bytes(other))
        assert refused.value.reason == "not_the_factory_program", hex(at)


def test_a_table_with_two_different_factory_copies_is_refused() -> None:
    other = bytearray(base_image())
    other[HOMES["timing_trim_a"][1]] ^= 0x01
    with pytest.raises(ReceiverError) as refused:
        patched(bytes(other))
    assert refused.value.reason == "copies_differ"


def test_limits_for_a_table_the_receiver_does_not_hold_are_refused() -> None:
    fewer = LIMITS.model_copy(update={"tables": LIMITS.tables[1:]})
    with pytest.raises(ReceiverError) as refused:
        with_receiver(
            base_image(), RECIPE, ROM_MAP.checksums, limits=fewer, rom_map=ROM_MAP, code=CODE
        )
    assert refused.value.reason == "tables_disagree"


def test_code_built_for_another_address_is_refused() -> None:
    moved = dataclasses.replace(CODE, base=CODE.base + 0x100)
    with pytest.raises(ReceiverError) as refused:
        with_receiver(
            base_image(), RECIPE, ROM_MAP.checksums, limits=LIMITS, rom_map=ROM_MAP, code=moved
        )
    assert refused.value.reason == "wrong_base"


def test_the_committed_binary_is_what_the_source_builds(tmp_path: Path) -> None:
    if shutil.which("sh-elf-gcc") is None:
        pytest.skip("no sh-elf-gcc on this machine")
    subprocess.run([str(SOURCE / "build.sh"), str(tmp_path)], check=True, timeout=60)  # noqa: S603
    for name in ("receiver.bin", "receiver.json"):
        assert (tmp_path / name).read_bytes() == (SOURCE / name).read_bytes(), name


# --- through Nissan's own program ------------------------------------------------------

DISPATCH, FACTORY_START_UP = 0x0CF9FC, 0x028E14
BUFFER, PENDING, LENGTH, SESSION = 0xFFFFA35C, 0xFFFFA560, 0xFFFFA568, 0xFFFFA570


@pytest.fixture(scope="module")
def real() -> tuple[bytes, bytes]:
    """The base image and the finished one, from the operator's ROMs."""
    bench, truck = bench_ecu_image(), bench_conversion_tune()
    if bench is None or truck is None:
        pytest.skip("the operator's ROM images are not on this machine")
    base = build_image(bench, truck, RECIPE, ROM_MAP.checksums).image
    return base, patched(base)


def start_factory(image: bytes) -> Sh2:
    cpu = Sh2(image)
    cpu.stubs = {0x08F65A: lambda _cpu: None, 0x02E080: lambda _cpu: None}
    cpu.call(FACTORY_START_UP, limit=2_000_000)
    cpu.store(R.rpm.address, 2, 52)
    cpu.store(R.speed, 1, 0)
    return cpu


def dispatch(cpu: Sh2, request: bytes, *, session: int = 0x4000) -> bytes:
    """One request through the factory CAN dispatcher; the reply it would send."""
    for k, byte in enumerate(request):
        cpu.ram[BUFFER + k] = byte
    cpu.store(PENDING, 1, 0x02)
    cpu.store(PENDING + 0x0C, 1, 0)
    cpu.store(LENGTH, 2, len(request))
    cpu.store(SESSION, 2, session)
    cpu.r[4] = 0
    cpu.call(DISPATCH, limit=2_000_000)
    return bytes(cpu.ram[BUFFER + k] for k in range(cpu.load(LENGTH, 2)))


def test_the_factory_start_up_fills_the_live_tables(real: tuple[bytes, bytes]) -> None:
    base, image = real
    cpu = start_factory(image)
    live = bytes(cpu.ram[R.live + k] for k in range(R.size))
    assert live == flashed_window(base)


TRIM_LOOKUP, COOLANT, LOAD_X = 0x04E6D8, 0xFFFF1079, 0xFFFF103E
HIGH_DET, PEDAL, TRIMS = 0xFFFF283F, 0xFFFF2841, (0xFFFF1777, 0xFFFF177A)


def test_a_rom_made_from_nissans_own_runs_nissans_tables() -> None:
    """W13.B3's known answer, in the real program: start-up fills the live tables with the
    factory copies, and the factory's timing lookup then gives what it gives in Nissan's ROM,
    except below 56 degC, where Nissan's reads the cold table this ROM does not have."""
    nissan = operator_image("nissan")
    if nissan is None:
        pytest.skip("Nissan's unpatched ROM is not on this machine")
    image = patched(build_image(nissan, nissan, RECIPE, ROM_MAP.checksums).image)
    ours, theirs = start_factory(image), start_factory(nissan)
    for table in R.tables:
        copy = TABLES.get(f"{table.id}_calibration", TABLES[table.id]).offset
        assert copy is not None
        size = TABLES[table.id].size
        live = bytes(ours.ram[R.live + table.offset + k] for k in range(size))
        assert live == nissan[copy : copy + size], table.id

    rpm_axis = nissan[TABLES["timing_trim_rpm_axis"].offset :][:16]
    load_axis = nissan[TABLES["timing_trim_load_axis"].offset :][:16]

    def differ(coolant: int, high_det: int) -> list[tuple[int, int, int]]:
        found = []
        for row, col in itertools.product(range(16), range(16)):
            trims = []
            for cpu in (theirs, ours):
                cpu.store(R.rpm.address, 2, rpm_axis[row] * 4)
                for at, value in (
                    (LOAD_X, load_axis[col]),
                    (COOLANT, coolant),
                    (HIGH_DET, high_det),
                    (PEDAL, 0),
                ):
                    cpu.store(at, 1, value)
                cpu.call(TRIM_LOOKUP)
                trims.append([cpu.load(at, 1) & 0x7F for at in TRIMS])
            if trims[0] != trims[1]:
                found.append((row, col, trims[0][0] - trims[1][0]))
        return found

    assert differ(coolant=130, high_det=0) == []
    assert differ(coolant=130, high_det=0x40) == []
    cold = differ(coolant=90, high_det=0)
    assert len(cold) == 9
    assert {row for row, _, _ in cold} == {5, 6}
    assert {less for *_, less in cold} == {2, 3, 4}


def test_the_factory_dispatcher_carries_a_change_from_request_to_reply(
    real: tuple[bytes, bytes],
) -> None:
    cpu = start_factory(real[1])
    status = dispatch(cpu, bytes([R.service.sid, STATUS]))
    assert status[:6] == bytes([R.service.sid | 0x40, STATUS]) + MAGIC.to_bytes(4, "big")
    assert dispatch(cpu, bytes([R.service.sid, BEGIN]))[:2] == bytes([0xFA, BEGIN])
    was = cpu.load(R.live + 63, 1)
    assert dispatch(cpu, bytes([R.service.sid, STAGE, 0, 63, was + 2])) == b"\xfa\x03\x00\x3f"
    staged = bytes(cpu.ram[R.staged + k] for k in range(R.size))
    assert dispatch(cpu, bytes([R.service.sid, USE]) + checksum(staged))[:2] == b"\xfa\x04"
    assert cpu.load(R.live + 63, 1) == was + 2


def test_the_factory_dispatcher_sends_its_refusals(real: tuple[bytes, bytes]) -> None:
    base, image = real
    # The known answer first: Nissan's own program does not have the service.
    assert dispatch(start_factory(base), bytes([R.service.sid, STATUS])) == b"\x7f\xba\x11"
    cpu = start_factory(image)
    assert dispatch(cpu, bytes([R.service.sid, 9])) == b"\x7f\xba\x12"
    # And outside a diagnostic session it is not offered at all.
    assert dispatch(cpu, bytes([R.service.sid, STATUS]), session=0x0080) == b"\x7f\xba\x80"


def test_the_receiver_changes_only_what_the_recipe_lists(real: tuple[bytes, bytes]) -> None:
    base, image = real
    listed = {R.service.map_byte, *range(R.service.entry, R.service.entry + 24)}
    listed |= set(range(R.start_up_hook.address, R.start_up_hook.address + 4))
    listed |= {at + k for t in R.tables for at in t.pointers for k in range(4)}
    listed |= set(range(R.config, R.code + len(CODE.code)))
    for word in (ROM_MAP.checksums.sum_offset, ROM_MAP.checksums.xor_offset):
        listed |= set(range(word, word + 4))
    changed = {a for a in range(BOOT.stop, len(base)) if base[a] != image[a]}
    assert changed <= listed
