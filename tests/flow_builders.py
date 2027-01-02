"""An ECM running the compiled flow correction of receiver version 3 (W12.F8).

:class:`FlowEcm` runs ``firmware/ecm-ram-tables/v3/receiver.bin`` in the SH-2 interpreter,
over a stand-in for Nissan's routine or, given a real image, over the routine itself.
"""

from __future__ import annotations

import random
import struct

from src.analysis.canary_program import canary_rom_map, load_canary_program, with_receiver
from src.analysis.ecm_receiver import receiver_code, receiver_config, receiver_layout
from src.analysis.flow_correction import STATE_SIZE, FlowState, read_state
from src.paths import REPO_ROOT
from tests.receiver_builders import LIMITS, PLATFORM, ROM_MAP, R, base_image
from tests.sh2_interpreter import Sh2

RECIPE_PATH = PLATFORM / "canary_program_v3.yaml"
V3 = load_canary_program(RECIPE_PATH)
R3 = V3.receiver
assert R3.flow is not None
FLOW = R3.flow
CODE3 = receiver_code(R3)
assert CODE3.cycle is not None
CYCLE: int = CODE3.cycle
SOURCE3 = REPO_ROOT / "firmware" / R3.firmware
MAP3 = canary_rom_map(ROM_MAP, V3)
LAYOUT3 = receiver_layout(R3, LIMITS, MAP3)
CONFIG3 = receiver_config(R3, LIMITS, MAP3)
GAIN_AT = next(t.offset for t in R3.tables if t.own is not None)
GAIN = R3.live + GAIN_AT
STACK = range(0xFFFF9F00, 0xFFFFA000)
#: What the code may write, its stack apart.
OURS = {
    *range(FLOW.state, FLOW.state + STATE_SIZE),
    FLOW.ecm.word,
    FLOW.ecm.word + 1,
    FLOW.slot_ram + 1,
}


def base_image3() -> bytes:
    """:func:`~tests.receiver_builders.base_image` with the v3 recipe's calibration."""
    image = bytearray(base_image())
    for edit in V3.calibration.edits:
        image[edit.address] = edit.value
    struct.pack_into(">I", image, FLOW.hook.address, FLOW.hook.was)
    return bytes(image)


def patched3(base: bytes) -> bytes:
    return with_receiver(base, V3, ROM_MAP.checksums, limits=LIMITS, rom_map=ROM_MAP, code=CODE3)


def message(  # noqa: PLR0913
    ratio: int, counter: int, *, status: int = 1, temperature: int = 0x3000, spoil: int = 0
) -> bytes:
    """The seven bytes CANary sends. ``spoil`` is flipped in the checksum."""
    body = struct.pack(">HHBB", ratio, temperature, status, counter & 0xFF)
    return body + bytes([FLOW.message.checksum_of(body + b"\0") ^ spoil])


class CountingSh2(Sh2):
    """Counts the instructions run with interrupts held off."""

    def __init__(self, image: bytes) -> None:
        super().__init__(image)
        self.sr = 0
        self.masked = self.longest = 0

    def _execute(self, pc: int) -> tuple[int, bool] | None:
        if self.sr & 0xF0 == 0xF0:
            self.masked += 1
            self.longest = max(self.longest, self.masked)
        else:
            self.masked = 0
        return super()._execute(pc)


class FlowEcm:
    def __init__(self, image: bytes, *, real: bool = False, start: bool = True) -> None:
        self.cpu, self.real = CountingSh2(image), real
        noise = random.Random(4)  # noqa: S311
        for span in (range(FLOW.state, FLOW.state + STATE_SIZE), range(R.state, R.staged + R.size)):
            self.cpu.ram |= {a: noise.randrange(256) for a in span}
        self.next_called = 0
        #: What the stand-in writes: Nissan's word and pressure factor.
        self.nissan, self.factor = 4_200, 240
        self.cpu.stubs = {R.start_up_hook.was: lambda _cpu: None}
        if not real:
            self.cpu.stubs[FLOW.hook.was] = self._nissans_routine
        ecm = FLOW.ecm
        for k in range(10):
            self.cpu.store(FLOW.slot_ram + k, 1, 0)
        self.cpu.store(ecm.flags, 1, 0xA8)  # other bits set too: they are not ours
        self.cpu.store(ecm.word, 2, 0)
        self.set(rpm=3_000, load=40_960, barometer=80.5)
        self.at = 1_000
        if start:
            self.start()

    def _nissans_routine(self, cpu: Sh2) -> None:
        self.next_called += 1
        ecm = FLOW.ecm
        flags = cpu.load(ecm.flags, 1) ^ 1 << ecm.skip_bit
        cpu.store(ecm.flags, 1, flags)
        if not flags >> ecm.skip_bit & 1:
            cpu.store(ecm.factor, 1, self.factor)
            cpu.store(ecm.word, 2, self.nissan)

    def start(self) -> None:
        self.cpu.r[15] = STACK.stop
        self.cpu.call(CODE3.start_up, limit=200_000)

    def set(
        self,
        *,
        rpm: float | None = None,
        load: int | None = None,
        barometer: float | None = None,
        gain: int | None = None,
    ) -> None:
        ecm = FLOW.ecm
        if rpm is not None:
            self.cpu.store(ecm.rpm, 2, int(rpm / ecm.rpm_per_count))
        if load is not None:
            self.cpu.store(ecm.load, 2, load)
        if barometer is not None:
            self.cpu.store(ecm.barometer, 2, int(barometer * 512))
        if gain is not None:
            self.cpu.store(GAIN, 2, gain)

    def hear(self, data: bytes) -> None:
        for k, byte in enumerate(data):
            self.cpu.ram[FLOW.slot_ram + 2 + k] = byte

    def call(self, *, ticks: int = 10) -> int:
        """One main cycle. The word after it."""
        cpu = self.cpu
        self.at += ticks
        cpu.store(FLOW.ecm.tick, 4, self.at)
        age = cpu.load(FLOW.slot_ram + 1, 1)
        cpu.store(FLOW.slot_ram + 1, 1, min(255, age + 1))
        saved = [0xC0DE0000 + k for k in range(8, 15)]
        cpu.r[8:15], cpu.gbr, cpu.macl, cpu.mach = saved, 0xFFFFA55C, 0x1234, 0x77
        cpu.r[15], cpu.sr = STACK.stop, 0
        cpu.writes.clear()
        cpu.longest = cpu.masked = cpu.executed = 0
        cpu.call(CYCLE, limit=50_000)
        assert (cpu.r[8:15], cpu.r[15], cpu.sr) == (saved, STACK.stop, 0)
        assert (cpu.gbr, cpu.macl, cpu.mach) == (0xFFFFA55C, 0x1234, 0x77)
        if not self.real:
            nissans = {FLOW.ecm.flags, FLOW.ecm.factor}
            written = {a for a, _ in cpu.writes} - nissans
            assert {a for a in written if a not in STACK} <= OURS
        return cpu.load(FLOW.ecm.word, 2)

    def run(self, ratio: int, *, calls: int = 12, counter: int = 1) -> int:
        """Good messages for ``calls`` cycles, the last of them one in which Nissan's routine
        did its work. The word after it."""
        for k in range(calls):
            self.hear(message(ratio, counter + k))
            word = self.call()
        if self.cpu.load(FLOW.ecm.flags, 1) >> FLOW.ecm.skip_bit & 1:
            self.hear(message(ratio, counter + calls))
            word = self.call()
        return word

    @property
    def state(self) -> FlowState:
        return read_state(bytes(self.cpu.ram[FLOW.state + k] for k in range(STATE_SIZE)))

    @property
    def age(self) -> int:
        return self.cpu.load(FLOW.slot_ram + 1, 1)
