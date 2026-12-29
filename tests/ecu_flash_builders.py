"""Builders for the ECU flash tests: an in-memory npkern ECU and its transports.

A test module is not a library, so these live here rather than in whichever
test happened to need them first (``tests/test_source_rules.py``, rule
``tests-import-other-tests``). :class:`FakeEcu` answers the npkern/entry command
subset over a 1 MiB flash with the real SH7058 erase geometry; the three links
drive it directly, through the CAN byte-pipe and through the K-line framing.
"""

from __future__ import annotations

import hashlib
from collections import deque
from functools import lru_cache
from types import SimpleNamespace
from typing import Any

from src.analysis.rom_image import checksum_values
from src.analysis.rom_map import load_rom_map
from src.control.ecu_flash import (
    CAN_RESPONSE_ID,
    _chunks,
    cks_add8,
    crc16,
    decode_frame,
    encode_frame,
)
from src.control.nonvolatile_write import (
    NonvolatileWriteSignals,
    SupplyVoltageReading,
)
from src.control.rom_backup import VehicleReading
from src.vehicle_state import VehicleState
from tests.rom_fixtures import PROFILE

#: The same chunks are compared several times a flash, and most are blank.
_chunk_crc = lru_cache(maxsize=8192)(crc16)

#: Seed and key the fake's SecurityAccess expects.
SEED = b"\x11\x22\x33\x44"
KEY = b"\xaa\xbb\xcc\xdd"


def erase_sectors() -> dict[int, tuple[int, int]]:
    """``index -> (start, end inclusive)`` from the shipped rom_map."""
    return {s.index: (s.start, s.end) for s in load_rom_map(PROFILE).erase_sectors}


def blank_image() -> bytearray:
    """A 1 MiB image of erased flash."""
    return bytearray(b"\xff" * load_rom_map(PROFILE).image_size)


def populated_image(*, patched: bool = False) -> bytearray:
    """An image whose flashable blocks actually hold bytes, selector set to match.

    ``blank_image`` is erased everywhere, which ``resolve_flash_plan`` now
    refuses: programming an all-0xFF block would leave the ECM reading blank
    flash where that block's tables belong. Anything testing a *successful* plan
    wants this.
    """
    rom_map = load_rom_map(PROFILE)
    image = blank_image()
    selector = rom_map.map_selector
    assert selector is not None
    pointer = selector.patched_pointer if patched else selector.stock_pointer
    image[selector.offset : selector.offset + 4] = pointer.to_bytes(4, "big")
    spans = erase_sectors()
    wanted = [8, 15] if patched else [8]
    for index in wanted:
        start, end = spans[index]
        image[start : end + 1] = bytes((i * 7 + index) & 0xFF for i in range(end + 1 - start))
    # Re-stamp the selector in case a block covered it (it does not on the N50,
    # but a map that placed it differently must not silently disagree).
    image[selector.offset : selector.offset + 4] = pointer.to_bytes(4, "big")
    return image


def stamp_checksums(image: bytes) -> bytes:
    """``image`` with its marker and checksum words made valid, as every image
    a flash may write must be."""
    spec = load_rom_map(PROFILE).checksums
    out = bytearray(image)
    for offset, value in spec.markers.items():
        out[offset : offset + 4] = value.to_bytes(4, "big")
    total, xor = checksum_values(bytes(out), spec)
    out[spec.sum_offset : spec.sum_offset + 4] = total.to_bytes(4, "big")
    out[spec.xor_offset : spec.xor_offset + 4] = xor.to_bytes(4, "big")
    return bytes(out)


class FakeEcu:
    """A 1 MiB flash answering the npkern/entry command subset."""

    def __init__(self, image: bytes, sectors: dict[int, tuple[int, int]]) -> None:
        self.mem = bytearray(image)
        self.sectors = sectors  # index -> (start, end inclusive)
        self.unprotected = False
        self.reset_count = 0
        #: address -> value to force on the next program, to fake a bad write.
        self.corrupt: dict[int, int] = {}
        #: What the CRC compare answers instead of the truth: ``True`` agrees with
        #: anything, ``False`` with nothing.
        self.crc_always: bool | None = None
        #: SIZ of every SID 23 read, in order.
        self.seen_steps: list[int] = []
        #: number of leading ``27 01`` requests to refuse with the boot delay.
        self.boot_delay = 0
        #: The requestSeed sub-function this ECU's program serves (stock 1, patched 3).
        self.seed_level = 0x01

    def replies(self, payload: bytes) -> list[bytes]:
        """Every frame one request draws; a responsePending ECU sends two."""
        return [self.handle(payload)]

    def handle(self, payload: bytes) -> bytes:
        sid = payload[0]
        if sid == 0x81:  # StartCommunication
            return b"\xc1\x67\x8f"
        if sid == 0x23:  # ReadMemoryByAddress
            addr = (payload[1] << 16) | (payload[2] << 8) | payload[3]
            n = payload[4]
            self.seen_steps.append(n)
            # npkern answers `63 <data> <AH> <AM> <AL>`: the trailing address is
            # part of the real reply, and it decides whether a step needs the
            # extended header.
            return b"\x63" + bytes(self.mem[addr : addr + n]) + payload[1:4]
        if sid == 0x11:  # reset
            self.reset_count += 1
            return b"\x51"
        if sid == 0x34:  # RequestDownload / FLREQ
            return b"\x74"
        if sid == 0xBC:  # flash sub-commands
            return self._flash(payload)
        if sid == 0xBE:  # kernel configuration; only the CRC compare is modelled
            return self._crc_compare(payload)
        if sid == 0x27:  # SecurityAccess
            return self._security(payload)
        if sid == 0x36:  # upload TransferData
            return b"\x76"
        if sid == 0x37:  # TransferExit
            return b"\x77"
        if sid == 0xBF:  # RAMjump
            return b"\xff"
        return bytes([0x7F, sid, 0x11])  # serviceNotSupported

    def _crc_compare(self, payload: bytes) -> bytes:
        """``BE 03 <chunk:2> <crc:2>x4``: npkern's ``cmd_romcrc``."""
        if payload[1] != 0x03 or len(payload) != 12:
            return b"\x7f\xbe\x12"
        start = int.from_bytes(payload[2:4], "big") * 256
        same = all(
            _chunk_crc(bytes(self.mem[start + i * 256 : start + (i + 1) * 256]))
            == int.from_bytes(payload[4 + 2 * i : 6 + 2 * i], "big")
            for i in range(4)
        )
        if self.crc_always is not None:
            same = self.crc_always
        return b"\xfe" if same else b"\x7f\xbe\x77"

    def _security(self, payload: bytes) -> bytes:
        if payload[1] == self.seed_level:
            if self.boot_delay > 0:
                self.boot_delay -= 1
                return b"\x7f\x27\x37"  # requiredTimeDelayNotExpired
            return b"\x67\x01" + SEED
        if payload[1] == self.seed_level + 1:
            return b"\x67\x02" if payload[2:] == KEY else b"\x7f\x27\x35"
        return b"\x7f\x27\x11"  # as the real handler answers a level it does not serve

    def _flash(self, payload: bytes) -> bytes:
        sub = payload[1]
        if sub == 0x55:  # unprotect
            self.unprotected = True
            return b"\xfc"
        if not self.unprotected:
            return b"\x7f\xbc\x22"  # conditionsNotCorrect
        if sub == 0x01:  # erase block
            start, end = self.sectors[payload[2]]
            self.mem[start : end + 1] = b"\xff" * (end + 1 - start)
            return b"\xfc"
        if sub == 0x02:  # write page
            addr = (payload[2] << 16) | (payload[3] << 8) | payload[4]
            data = payload[5:-1]
            if (cks_add8(payload[2:-1])) != payload[-1]:
                return b"\x7f\xbc\x33"  # checksum error
            self.mem[addr : addr + len(data)] = data
            for a, v in self.corrupt.items():
                if addr <= a < addr + len(data):
                    self.mem[a] = v
            return b"\xfc"
        return bytes([0x7F, 0xBC, 0x12])


class FakeLink:
    """A kernel link straight to a :class:`FakeEcu` (no framing)."""

    kind = "fake"
    max_read_step = 48

    def __init__(self, ecu: FakeEcu) -> None:
        self.ecu = ecu
        self.log: list[bytes] = []

    def xfer(self, payload: bytes, timeout: float = 0.8) -> bytes:
        self.log.append(payload)
        return self.ecu.handle(payload)

    def close(self) -> None:
        pass


class FakeBus:
    """A socketcan-shaped bus running the byte-pipe through a :class:`FakeEcu`.

    Bytes are assembled into messages as npkern does it (``iso_parserx``,
    cmd_parser.c), with no timeout: whatever is sent on the kernel's id is
    message bytes, and half a message leaves it waiting.
    """

    def __init__(self, ecu: FakeEcu) -> None:
        self.ecu = ecu
        self._rx: deque[SimpleNamespace] = deque()
        self._inbuf = bytearray()
        self.filters: list[dict[str, Any]] | None = None

    def set_filters(self, filters: list[dict[str, Any]]) -> None:
        self.filters = filters

    def send(self, message: Any) -> None:
        # The kernel never reads past the frame's own length.
        count = min(message.data[0], len(message.data) - 1)
        for byte in bytes(message.data[1 : 1 + count]):
            self._take(byte)

    def _take(self, byte: int) -> None:
        if not self._inbuf and byte & 0xC0 == 0x40:
            return  # "CARB mode, not supported": it cannot begin a message
        self._inbuf.append(byte)
        fmt = self._inbuf[0]
        header = 1 + (2 if fmt & 0x80 else 0) + (0 if fmt & 0x3F else 1)
        if len(self._inbuf) < header:
            return
        length = fmt & 0x3F or self._inbuf[header - 1]
        if len(self._inbuf) < header + length + 1:
            return
        message, self._inbuf = bytes(self._inbuf), bytearray()
        if sum(message[:-1]) & 0xFF != message[-1]:
            return  # dropped, and nothing is said about it
        for reply in self.ecu.replies(message[header:-1]):
            for chunk in _chunks(encode_frame(reply)):
                self._rx.append(
                    SimpleNamespace(
                        arbitration_id=CAN_RESPONSE_ID, data=bytes([len(chunk)]) + chunk
                    )
                )

    def recv(self, timeout: float = 0) -> SimpleNamespace | None:
        return self._rx.popleft() if self._rx else None

    def shutdown(self) -> None:
        pass


class FakeTransport:
    """A KlineTransport-shaped byte pipe running frames through a FakeEcu.

    Serves ``read_exact`` rather than whole frames, so :class:`SciKernelLink`
    parses both the single-length and the extended (``00 <len>``) header itself.
    """

    def __init__(self, ecu: FakeEcu) -> None:
        self.ecu = ecu
        self._rx = bytearray()
        self.char_s = 10.0 / 10400
        self.baud = 10400
        self.bauds: list[int] = []  # every re-time, in order
        self.profile = SimpleNamespace(timing=SimpleNamespace(p3_min_ms=55.0))
        self.start_comm_calls = 0

    def send_frame(self, frame: bytes) -> None:
        for reply in self.ecu.replies(decode_frame(frame)):
            self._rx += encode_frame(reply)

    def read_exact(self, count: int, timeout_s: float) -> bytes:
        if len(self._rx) < count:
            # What KlineTransport raises when the line goes quiet.
            raise RuntimeError(f"{len(self._rx)} of {count} bytes within {timeout_s:.3f} s")
        out = bytes(self._rx[:count])
        del self._rx[:count]
        return out

    def set_baud(self, baud: int, *, inter_byte_gap_ms: float = 0.0) -> None:
        self.baud = baud
        self.bauds.append(baud)

    def start_communication(self, target: int | None = None) -> None:
        self.start_comm_calls += 1


# -- what a flash job needs around the ECU ---------------------------------
# Shared by the job tests and the conversion round trip: a test module is not
# a library, so these live here rather than being imported across tests.

KERNEL = b"\xde\xad\xbe\xef" * 8
KERNEL_SHA = hashlib.sha256(KERNEL).hexdigest()


def signals(state: str = "ignition_only", rpm: float = 0.0) -> NonvolatileWriteSignals:
    return NonvolatileWriteSignals(
        vehicle_state=VehicleState(
            state=state,  # type: ignore[arg-type]
            rpm=rpm,
            broadcast_rpm=rpm,
            coolant_temp=20.0,
            run_time=0.0,
            obd_freshness_seconds=0.1,
            can_freshness_seconds=0.1,
        ),
        vehicle_speed_kph=0.0,
        vehicle_speed_freshness_seconds=0.1,
        battery_voltage=SupplyVoltageReading(
            volts=12.6, source="sensor:SUPPLY_VOLTAGE", age_seconds=0.2
        ),
        ups_soc_percent=95.0,
    )


def kernel_signals(
    *,
    broadcast_rpm: float | None = None,
    speed: float | None = 0.0,
    speed_age: float | None = 90.0,
    volts: float = 12.6,
) -> NonvolatileWriteSignals:
    """What the same reader returns once the kernel runs: the ECM answers no OBD,
    so everything it supplied is as old as the bring-up, and only what other
    hardware measures is still live."""
    return NonvolatileWriteSignals(
        vehicle_state=VehicleState(
            state="passive",
            rpm=0.0,
            broadcast_rpm=broadcast_rpm,
            coolant_temp=20.0,
            run_time=0.0,
            obd_freshness_seconds=90.0,
            can_freshness_seconds=90.0,
            passive=True,
        ),
        vehicle_speed_kph=speed,
        vehicle_speed_freshness_seconds=speed_age,
        battery_voltage=SupplyVoltageReading(
            volts=volts, source="sensor:SUPPLY_VOLTAGE", age_seconds=0.1
        ),
        ups_soc_percent=95.0,
    )


def vehicle_reading(state: str = "ignition_only") -> VehicleReading:
    return VehicleReading(
        state=state,
        rpm=0.0,
        broadcast_rpm=0.0,
        watch_unavailable=None,
    )
