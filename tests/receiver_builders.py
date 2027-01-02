"""An ECM running the compiled RAM-table receiver, and a CAN bus with it on (W12).

:class:`Ecm` runs ``firmware/ecm-ram-tables/receiver.bin`` in the SH-2 interpreter.
:class:`ReceiverBus` puts it behind ISO-TP and the diagnostic sessions, so CANary's own
link is tested against the code that is in the ECM and not a fake of it.
"""

from __future__ import annotations

import random
import struct
from collections import deque
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

import can

from src.analysis.canary_program import canary_rom_map, load_canary_program, with_receiver
from src.analysis.ecm_receiver import (
    ReceiverCode,
    load_receiver_code,
    receiver_config,
    receiver_layout,
)
from src.analysis.ram_tables import RamTables, load_ram_tables
from src.analysis.rom_map import load_rom_map
from src.control import ram_table_receiver as rr
from src.control.rom_backup_recipe import BackupRecipe, load_backup_recipe
from src.paths import DATA_DIR, REPO_ROOT
from src.vehicle.platforms import CANARY_PROGRAM_FILE
from tests.sh2_interpreter import Sh2

SOURCE = REPO_ROOT / "firmware" / "ecm-ram-tables"
PLATFORM = DATA_DIR / "platforms" / "nissan-xterra-n50"
ROM_MAP = load_rom_map(DATA_DIR / "nissan-xterra-2008")
RECIPE = load_canary_program(PLATFORM / CANARY_PROGRAM_FILE)
LIMITS = load_ram_tables(PLATFORM / "ram_tables.yaml", ROM_MAP)
CODE = load_receiver_code(SOURCE)
R = RECIPE.receiver
HOMES = RECIPE.homes
TABLES = {t.id: t for t in ROM_MAP.tables}
MESSAGE = 0xFFFFA35D
STATUS, BEGIN, STAGE, USE, FLASHED = 1, 2, 3, 4, 5
NO_SUBFUNCTION, BAD_LENGTH, NOT_PARKED, NOT_BEGUN = 0x12, 0x13, 0x22, 0x24
OUT_OF_RANGE, BAD_SUM = 0x31, 0x72


#: What the lean limit reads from flash beside the live tables: the axes of the fuel targets
#: and Fuel Comp, the load scale, the schedule's ceiling and the two multipliers. Facts of
#: the vehicle's files and docs, not ROM bytes.
LOOKUPS = {
    0xCAA5: bytes([24, 32, 40, 56, 72, 80, 88, 104]),
    0xC894: bytes([52, 68, 93, 100, 108, 110, 127, 128]),
    0xCACD: bytes(range(8, 129, 8)),
    0xCB29: bytes([*range(16, 241, 16), 255]),
    0x9416: (44_019).to_bytes(2, "big"),
    0xD8B3: b"\xff" * 16,
    0x89D2: bytes([226]),
    0x88AD: bytes([3]),
}


def checksum(data: bytes) -> bytes:
    total = 0x811C9DC5
    for (word,) in struct.iter_unpack(">I", data):
        total = (total ^ word) * 0x01000193 & 0xFFFFFFFF
        total ^= total >> 16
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
        "injector_flow_scaler": (4_519).to_bytes(2, "big"),
        # As the factory curve: flat at first, then rising to 62,215.
        "maf_transfer_curve": b"".join(
            max(0, 204 if 0 < k < 7 else 62_215 * k**3 // 63**3).to_bytes(2, "big")
            for k in range(64)
        ),
        "intake_cam_target": bytes(128 + k % 71 for k in range(256)),
    }
    for address, held in LOOKUPS.items():
        image[address : address + len(held)] = held
    for table in R.tables:
        homes = HOMES[table.id]
        for home in homes:
            image[home : home + len(cells[table.id])] = cells[table.id]
        for k, at in enumerate(table.pointers):
            struct.pack_into(">I", image, at, homes[k % len(homes)])
    struct.pack_into(">I", image, R.start_up_hook.address, R.start_up_hook.was)
    image[R.service.map_byte] = 0xFF
    image[R.service.entry : R.service.entry + 24] = b"\x51" + bytes(23)
    image[0x0E0000:] = RECIPE.above_program
    return bytes(image)


def patched(base: bytes, limits: RamTables = LIMITS) -> bytes:
    return with_receiver(base, RECIPE, ROM_MAP.checksums, limits=limits, rom_map=ROM_MAP, code=CODE)


class Ecm:
    """The compiled receiver with a parked engine at idle."""

    def __init__(self, image: bytes, code: ReceiverCode = CODE) -> None:
        self.cpu, self.image, self.code = Sh2(image), image, code
        # Power-up noise, so anything start-up forgets to set shows.
        noise = random.Random(9)  # noqa: S311
        self.cpu.ram |= {a: noise.randrange(256) for a in range(R.state, R.staged + R.size)}
        #: ``False``: the program in it is another, which does not know the service.
        self.has_receiver = True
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
        self._call(self.code.start_up)

    def send(self, *body: int | bytes) -> bytes | int:
        """The reply after the service byte, or the refusal code."""
        request = b"".join(b if isinstance(b, bytes) else bytes([b]) for b in body)
        self.refused, self.length = None, -1
        for k, byte in enumerate(request):
            self.cpu.ram[MESSAGE + k] = byte
        self._call(self.code.service, MESSAGE, len(request))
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


def lean_inputs(image: bytes) -> dict[str, bytes]:
    return LAYOUT.read_lean_inputs(lambda at, size: image[at : at + size])


def flashed_window(image: bytes) -> bytes:
    window = bytearray(b"\xff" * R.size)
    for table in R.tables:
        size, home = TABLES[table.id].size, HOMES[table.id][0]
        window[table.offset : table.offset + size] = image[home : home + size]
    return bytes(window)


def offset_of(table: str, cell: int = 0) -> int:
    return next(t.offset for t in R.tables if t.id == table) + cell


#: The map of CANary's own ROM, as the ROM library derives it.
CANARY_MAP = canary_rom_map(ROM_MAP, RECIPE)
LAYOUT = receiver_layout(R, LIMITS, CANARY_MAP)
CONFIG = receiver_config(R, LIMITS, CANARY_MAP)
#: The limits built into the ECM, in the planner's place: for comparing the two. The ECM
#: does not check the combined lean limit.
ECM_LIMITS = LIMITS.model_copy(
    update={
        "tables": [t.in_ecm for t in LIMITS.tables],
        "combined_lean": LIMITS.combined_lean.model_copy(update={"max_percent": 99.0}),
    }
)
ECM_LAYOUT = receiver_layout(R, ECM_LIMITS, CANARY_MAP)
CALIBRATION_ID = range(0x8204, 0x820F)
REQUEST_ID, RESPONSE_ID = 0x7E0, 0x7E8


class ReceiverBus:
    """can0 with ``ecm`` on it. Read by ``CanObdClient``, so what CANary sends is framed,
    flow-controlled and reassembled for real, then run by the compiled receiver."""

    def __init__(self, ecm: Ecm) -> None:
        self.ecm = ecm
        self.session = 0x81
        #: Every whole request received, session steps included.
        self.requests: list[bytes] = []
        self.closed = False
        #: What the ECM does with a request before answering it: return ``False`` to lose
        #: the request, ``None`` to run it and lose the reply.
        self.on_request: Callable[[bytes], bool | None] = lambda _request: True
        #: Flow control the ECM answers a First Frame with: block size, separation.
        self.flow = bytes([0x30, 0, 0])
        self._out: deque[bytes] = deque()
        self._after_flow: list[bytes] = []
        self._incoming, self._expected = b"", 0
        self._since_flow = 0

    # -- python-can's side --------------------------------------------------

    def set_filters(self, _filters: Any) -> None: ...

    def shutdown(self) -> None:
        self.closed = True

    def recv(self, timeout: float | None = None) -> can.Message | None:
        if not self._out:
            return None
        return can.Message(
            arbitration_id=RESPONSE_ID, data=self._out.popleft(), is_extended_id=False
        )

    def send(self, message: can.Message) -> None:
        assert message.arbitration_id == REQUEST_ID
        data = bytes(message.data)
        kind = data[0] >> 4
        if kind == 0:
            self._received(data[1 : 1 + data[0]])
        elif kind == 1:
            self._expected, self._incoming = (data[0] & 0xF) << 8 | data[1], data[2:]
            self._since_flow = 0
            self._out.append(self.flow)
        elif kind == 2:
            self._continue(data)
        else:
            self._out.extend(self._after_flow)
            self._after_flow = []

    def _continue(self, data: bytes) -> None:
        number = (len(self._incoming) - 6) // 7 + 1
        assert data[0] & 0xF == number & 0xF, "a consecutive frame out of order"
        assert self.flow not in self._out, "sent before the ECM's flow control was read"
        self._incoming += data[1:]
        self._since_flow += 1
        if len(self._incoming) >= self._expected:
            self._received(self._incoming[: self._expected])
        elif self.flow[1] and self._since_flow == self.flow[1]:
            self._since_flow = 0
            self._out.append(self.flow)

    # -- the ECM's ----------------------------------------------------------

    def _received(self, request: bytes) -> None:
        self.requests.append(request)
        fate = self.on_request(request)
        if fate is False:
            return
        reply = self._answer(request)
        if fate is None:
            return
        if len(reply) <= 7:
            self._out.append(bytes([len(reply)]) + reply)
            return
        self._out.append(struct.pack(">H", 0x1000 | len(reply)) + reply[:6])
        rest = [reply[at : at + 7] for at in range(6, len(reply), 7)]
        self._after_flow = [bytes([0x20 | (n & 0xF)]) + c for n, c in enumerate(rest, start=1)]

    def _answer(self, request: bytes) -> bytes:
        service, body = request[0], request[1:]
        if service == 0x10:
            if body == b"\xfb" and self.session == 0x81:
                return bytes([0x7F, 0x10, 0x12])  # `10 85` comes first
            self.session = body[0]
            return bytes([0x50]) + body
        if self.session != 0xFB:
            return bytes([0x7F, service, 0x80])
        if service == 0x23:
            address, size = struct.unpack(">IH", body)
            assert size <= 63, "this ECM refuses a longer read"
            return b"\x63" + self._memory(address, size)
        if service != R.service.sid or not self.ecm.has_receiver:
            return bytes([0x7F, service, 0x11])
        answer = self.ecm.send(body)
        if isinstance(answer, int):
            return bytes([0x7F, service, answer])
        return bytes([service + 0x40]) + answer

    def _memory(self, address: int, size: int) -> bytes:
        if address < len(self.ecm.image):
            return self.ecm.image[address : address + size]
        return self.ecm.ram(address, size)


def recipe() -> BackupRecipe:
    """The vehicle's own session steps, with a request timeout a test can wait for."""
    loaded = load_backup_recipe(PLATFORM / "rom_backup.yaml", None)
    pacing = loaded.pacing.model_copy(update={"request_timeout_seconds": 0.02})
    return loaded.model_copy(update={"pacing": pacing})


def named(image: bytes) -> bytes:
    """``image`` reporting CANary's calibration id, as a built one does."""
    out = bytearray(image)
    out[CALIBRATION_ID.start : CALIBRATION_ID.stop] = b"1ZS44ACAN01"
    return bytes(out)


def session(bus: ReceiverBus, config: bytes = CONFIG) -> AbstractContextManager[rr.ReceiverLink]:
    return rr.receiver_session(
        open_bus=lambda: bus,  # type: ignore[arg-type, return-value]
        spec=R,
        layout=LAYOUT,
        config=config,
        recipe=recipe(),
    )
