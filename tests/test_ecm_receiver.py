"""CANary's own code in the ECM, run as compiled (W12.B).

Every test runs ``firmware/ecm-ram-tables/receiver.bin`` in the SH-2 interpreter. Most use
a made-up image, so they run anywhere; the last group sends requests through Nissan's own
dispatcher and skips where the operator's ROMs are absent.
"""

from __future__ import annotations

import dataclasses
import random
import shutil
import struct
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from src.analysis.canary_program import (
    BOOT,
    CANARY_PROGRAM_FILE,
    build_image,
    load_canary_program,
    with_receiver,
)
from src.analysis.ecm_receiver import MAGIC, ReceiverError, load_receiver_code
from src.analysis.ram_tables import RamTableRefusalError, _check_limits, load_ram_tables, value_mask
from src.analysis.rom_map import load_rom_map
from src.paths import DATA_DIR, REPO_ROOT
from tests.rom_fixtures import bench_conversion_tune, bench_ecu_image
from tests.sh2_interpreter import Sh2

SOURCE = REPO_ROOT / "firmware" / "ecm-ram-tables"
PLATFORM = DATA_DIR / "platforms" / "nissan-xterra-n50"
ROM_MAP = load_rom_map(DATA_DIR / "nissan-xterra-2008")
RECIPE = load_canary_program(PLATFORM / CANARY_PROGRAM_FILE)
LIMITS = load_ram_tables(PLATFORM / "ram_tables.yaml", ROM_MAP)
CODE = load_receiver_code(SOURCE)
R = RECIPE.receiver
HOMES = {t.id: t.factory for t in RECIPE.tables}
TABLES = {t.id: t for t in ROM_MAP.tables}
MESSAGE = 0xFFFFA35D
STATUS, BEGIN, STAGE, USE, FLASHED = 1, 2, 3, 4, 5
NO_SUBFUNCTION, BAD_LENGTH, NOT_PARKED, NOT_BEGUN = 0x12, 0x13, 0x22, 0x24
OUT_OF_RANGE, BAD_SUM = 0x31, 0x72


def checksum(data: bytes) -> bytes:
    total = 0x811C9DC5
    for (word,) in struct.iter_unpack(">I", data):
        total = (total ^ word) * 0x01000193 & 0xFFFFFFFF
    return struct.pack(">I", total)


def base_image() -> bytes:
    """A made-up program with only what the receiver looks at, and plausible tables."""
    image = bytearray(random.Random(3).randbytes(0x0DE000) + b"\xff" * 0x022000)  # noqa: S311
    for at, word in ROM_MAP.checksums.markers.items():
        struct.pack_into(">I", image, at, word)
    cells = {
        "fuel_targets": bytes(140 + k % 40 for k in range(64)),
        "timing_trim_a": bytes(55 + k % 8 | (0x80 if k % 3 == 0 else 0) for k in range(256)),
        "timing_trim_b": bytes(54 + k % 9 | (0x80 if k % 5 == 0 else 0) for k in range(256)),
        "fuel_compensation": bytes(128 + k % 6 for k in range(256)),
        "k_constant": (28_715).to_bytes(2, "big"),
    }
    for table in R.tables:
        homes = HOMES[table.id]
        for home in homes:
            image[home : home + len(cells[table.id])] = cells[table.id]
        for k, at in enumerate(table.pointers):
            struct.pack_into(">I", image, at, homes[k % len(homes)])
    struct.pack_into(">I", image, R.start_up_hook.address, R.start_up_hook.was)
    image[R.service.map_byte] = 0xFF
    image[R.service.entry : R.service.entry + 24] = b"\x51" + bytes(23)
    return bytes(image)


def patched(base: bytes) -> bytes:
    return with_receiver(base, RECIPE, ROM_MAP.checksums, limits=LIMITS, rom_map=ROM_MAP, code=CODE)


class Ecm:
    """The compiled receiver with a parked engine at idle."""

    def __init__(self, image: bytes) -> None:
        self.cpu, self.image = Sh2(image), image
        # Power-up noise, so anything start-up forgets to set shows.
        noise = random.Random(9)  # noqa: S311
        self.cpu.ram |= {a: noise.randrange(256) for a in range(R.state, R.staged + R.size)}
        self.next_called = 0
        self.refused: int | None = None
        self.length = -1
        self.cpu.stubs = {
            R.start_up_hook.was: self._next,
            R.calls.refuse: self._refuse,
            R.calls.reply: self._reply,
        }
        self.set(rpm=650, km_h=0)
        self.start()

    def _next(self, _cpu: Sh2) -> None:
        self.next_called += 1

    def _refuse(self, cpu: Sh2) -> None:
        self.refused = cpu.r[5] & 0xFF

    def _reply(self, cpu: Sh2) -> None:
        self.length = cpu.r[5]

    def set(self, *, rpm: float, km_h: int) -> None:
        self.cpu.store(R.rpm.address, 2, int(rpm / R.rpm.rpm_per_count))
        self.cpu.store(R.speed, 1, km_h // 2)

    def _call(self, address: int, *args: int) -> None:
        saved = [0xC0DE0000 + k for k in range(8, 15)]
        self.cpu.r[8:15], self.cpu.gbr, self.cpu.macl = saved, 0xFFFFA55C, 0x1234
        stack = self.cpu.r[15]
        for k, value in enumerate(args):
            self.cpu.r[4 + k] = value
        self.cpu.writes.clear()
        self.cpu.call(address, limit=2_000_000)
        # What the factory code around it relies on.
        assert (self.cpu.r[8:15], self.cpu.r[15]) == (saved, stack)
        assert (self.cpu.gbr, self.cpu.macl) == (0xFFFFA55C, 0x1234)

    def start(self) -> None:
        self._call(CODE.start_up)

    def send(self, *body: int | bytes) -> bytes | int:
        """The reply after the service byte, or the refusal code."""
        request = b"".join(b if isinstance(b, bytes) else bytes([b]) for b in body)
        self.refused, self.length = None, -1
        for k, byte in enumerate(request):
            self.cpu.ram[MESSAGE + k] = byte
        self._call(CODE.service, MESSAGE, len(request))
        if self.refused is not None:
            assert self.length == 0
            return self.refused
        return bytes(self.cpu.ram[MESSAGE + k] for k in range(self.length))

    def ram(self, at: int, size: int = R.size) -> bytes:
        return bytes(self.cpu.ram[at + k] for k in range(size))

    @property
    def live(self) -> bytes:
        return self.ram(R.live)

    def stage(self, offset: int, data: bytes) -> bytes | int:
        return self.send(STAGE, struct.pack(">H", offset), data)

    def change(self, cells: dict[int, int]) -> bytes | int:
        """Begin, stage single bytes, and use them."""
        self.send(BEGIN)
        for offset, raw in cells.items():
            if isinstance(refused := self.stage(offset, bytes([raw])), int):
                return refused
        return self.use()

    def use(self) -> bytes | int:
        return self.send(USE, checksum(self.ram(R.staged)))


@pytest.fixture(scope="module")
def image() -> bytes:
    return patched(base_image())


@pytest.fixture
def ecm(image: bytes) -> Ecm:
    return Ecm(image)


def flashed_window(image: bytes) -> bytes:
    window = bytearray(b"\xff" * R.size)
    for table in R.tables:
        size, home = TABLES[table.id].size, HOMES[table.id][0]
        window[table.offset : table.offset + size] = image[home : home + size]
    return bytes(window)


def offset_of(table: str, cell: int = 0) -> int:
    return next(t.offset for t in R.tables if t.id == table) + cell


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
    # Gaps, runs over an end, and half of K, which is one two-byte cell.
    [(0x042, 1), (0x03F, 2), (0x3FF, 2), (0x400, 1), (0xFFFF, 1), (0x0FF, 2), (0x40, 1), (0x41, 1)],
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


# --- the ECM's limits are CANary's -----------------------------------------------------


@pytest.mark.parametrize("table", [t.id for t in R.tables])
def test_the_ecm_and_canary_allow_exactly_the_same_values(
    ecm: Ecm, image: bytes, table: str
) -> None:
    limits = next(t for t in LIMITS.tables if t.table == table)
    width, home = 2 if table == "k_constant" else 1, HOMES[table][0]
    was = int.from_bytes(image[home : home + width], "big")
    mask = value_mask(TABLES[table])
    value = was & mask
    furthest = (value - limits.max_decrease, value + limits.max_increase)
    edges = (limits.minimum, limits.maximum, value, *furthest)
    near = {e + d for e in edges for d in (-1, 0, 1)} | {0, mask}
    # Each with the flashed cell's flag bits, and with one of them flipped.
    flags = was & ~mask
    values = {v | flags for v in near} | {(was & mask) | flags ^ (0x80 & ~mask)}
    taken = []
    ecm.send(BEGIN)
    for value in sorted(values):
        staged = ecm.stage(offset_of(table), value.to_bytes(width, "big"))
        try:
            _check_limits(table, limits, mask, was, value)
            allowed = True
        except RamTableRefusalError:
            allowed = value == was
        assert isinstance(staged, bytes) if allowed else staged == OUT_OF_RANGE, value
        taken.append(allowed)
    assert any(taken)
    assert not all(taken)


def test_small_steps_cannot_add_up_past_the_limit(ecm: Ecm) -> None:
    at = offset_of("fuel_compensation")
    limit = next(t for t in LIMITS.tables if t.table == "fuel_compensation")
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
