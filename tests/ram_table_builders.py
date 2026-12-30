"""A patched ECM's memory service, faked at the K-line frame (W11).

``tests/test_ram_table_firmware.py`` sends the same frames to the real program
in an interpreter and to this fake, and compares the replies and the RAM, so the
fake cannot drift into answering what the ECM does not.
"""

from __future__ import annotations

import functools
from pathlib import Path

from src.analysis.ram_tables import RamTables, TableLayout, load_ram_tables, slot_layout
from src.analysis.rom_map import RomMap, load_rom_map
from src.collection.kline import protocol as kp
from src.collection.kline.transport import KlineTransport, Mode
from src.control.ram_table_writer import KlineTableLink
from src.paths import DATA_DIR
from tests.kline_builders import PINS, PROFILE, FakeLines, FakePort, World
from tests.receiver_builders import base_image

SPEC_FILE = DATA_DIR / "platforms" / "nissan-xterra-n50" / "ram_tables.yaml"
_START = bytes.fromhex("8110fc810e")
_START_REPLY = bytes.fromhex("83fc10c15d8f3c")


def rom_map() -> RomMap:
    return load_rom_map(DATA_DIR / "nissan-xterra-2008")


def spec() -> RamTables:
    return load_ram_tables(SPEC_FILE, rom_map())


def layout() -> TableLayout:
    return slot_layout(spec(), rom_map())


def flashed() -> bytes:
    """A synthetic map slot: plausible cells in the four tables, a pattern elsewhere."""
    table = bytearray((k * 7 + 3) & 0xFF for k in range(0x800))
    table[0x020:0x120] = bytes(55 | (0x80 if k % 3 == 0 else 0) for k in range(256))
    table[0x120:0x220] = bytes(54 | (0x80 if k % 5 == 0 else 0) for k in range(256))
    table[0x220:0x260] = bytes(140 + k % 8 for k in range(64))
    table[0x660:0x760] = bytes(130 + k % 4 for k in range(256))
    table[0x762:0x764] = (28_715).to_bytes(2, "big")
    return bytes(table)


def lean_inputs() -> dict[str, bytes]:
    """What the lean limit reads from flash beside the slot."""
    return layout().read_lean_inputs(flash_bytes)


@functools.cache
def _calibration() -> bytes:
    return base_image()


def flash_bytes(address: int, size: int) -> bytes:
    """The calibration beside the slot, as the receiver's made-up image has it."""
    return _calibration()[address : address + size]


def edited(table: bytes, cells: dict[int, int]) -> bytes:
    """``table`` with ``{offset: raw}`` replaced."""
    out = bytearray(table)
    for offset, raw in cells.items():
        out[offset] = raw
    return bytes(out)


class PatchedEcm:
    """Answers StartCommunication and service A1. ``ram`` is absolute."""

    def __init__(self, table: bytes) -> None:
        self.spec = spec()
        self.ram: dict[int, int] = {}
        self.poke(self.spec.window.address, table)
        self.poke(self.spec.restart_marker.address, b"\xaa\x55\x55\xaa")
        for source in layout().lean_sources:
            self.poke(source.address, flash_bytes(source.address, source.size))
        self.identity = self.spec.service.identity_bytes
        #: Every table or marker write that landed, in order.
        self.written: list[tuple[int, bytes]] = []
        #: Stop answering (and stop writing) after this many writes.
        self.dies_after: int | None = None
        #: Take the write, and lose the reply, on this one (1-based).
        self.loses_reply_of: int | None = None
        #: Flip a bit of the byte at this address as it is written.
        self.corrupts: int | None = None

    def poke(self, address: int, data: bytes) -> None:
        self.ram.update({address + k: byte for k, byte in enumerate(data)})

    def peek(self, address: int, length: int) -> bytes:
        return bytes(self.ram.get(address + k, 0) for k in range(length))

    @property
    def table(self) -> bytes:
        return self.peek(self.spec.window.address, self.spec.window.size)

    def restart(self, flash_slot: bytes) -> None:
        """What UpRev's start-up routine does: reload unless the marker is there."""
        marker = self.spec.restart_marker
        if int.from_bytes(self.peek(marker.address, 4), "big") != marker.loaded_value:
            self.poke(marker.address, marker.loaded_value.to_bytes(4, "big"))
            self.poke(self.spec.window.address, flash_slot)

    def __call__(self, frame: bytes) -> bytes | None:
        if self.dies_after is not None and len(self.written) >= self.dies_after:
            return None
        if frame == _START:
            return _START_REPLY
        reply = self.answer(kp.decode_length_frame(frame))
        return None if reply is None else kp.encode_length_frame(reply)

    def answer(self, request: bytes) -> bytes | None:
        sid, body = request[0], request[1:]
        if sid != 0xA1:
            return bytes([0x7F, sid, 0x11])
        if body[:1] == b"\x01":
            return b"\xe1" + self.peek(int.from_bytes(body[1:5], "big"), 32)
        if body[:1] == b"\x03":
            return b"\xe1" + self.identity
        if body[:1] != b"\x02":
            return b"\x7f\xa1\x12"
        address, data = int.from_bytes(body[1:5], "big"), bytearray(body[5:])
        if self.corrupts is not None and address <= self.corrupts < address + len(data):
            data[self.corrupts - address] ^= 1
        self.poke(address, bytes(data))
        self.written.append((address, bytes(data)))
        return None if len(self.written) == self.loses_reply_of else b"\xe1"


def link_to(ecm: PatchedEcm) -> tuple[KlineTableLink, World]:
    world = World()
    port = FakePort(world, ecm)
    transport = KlineTransport(
        PROFILE,
        mode=Mode.COMMAND,
        pins=PINS,
        open_port=lambda: port,
        open_lines=lambda: FakeLines(world),
        clock=world.clock,
        sleep=world.sleep,
        mark_port=lambda _: True,
    )
    transport.open()
    transport.start_communication()
    return KlineTableLink(transport, ecm.spec, sleep=world.sleep, clock=world.clock), world


KLINE_FIXTURE = Path(__file__).parent / "fixtures" / "kline" / "uprev_a1_exchanges.json"
