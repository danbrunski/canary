"""An ECM with a made-up EEPROM, on a CAN bus (W14). No byte of a real one is here.

:class:`EepromBus` is read and written by the real ``CanObdClient``, so requests are framed
and answers flow-controlled and reassembled as on the vehicle. It answers the way the bench
ECM did on 2026-12-29: service 0xA0 only in session 0xFB, which is entered from 0x85, the
first try at a request with "not finished", and Mode 09 only in the normal session.
"""

from __future__ import annotations

import struct
from collections import deque
from collections.abc import Callable
from typing import Any

import can

from src.analysis.eeprom import EEPROM_FILE, EepromRecipe, load_eeprom_recipe
from src.control.ecm_read_guard import VehicleReading
from src.paths import DATA_DIR

RECIPE_PATH = DATA_DIR / "platforms" / "nissan-xterra-n50" / EEPROM_FILE
REQUEST_ID, RESPONSE_ID = 0x7E0, 0x7E8
VIN = "1CANARYTESTVEH123"
#: Mode 09 PID 08's answers, distinct so that each names one record.
COUNTERS = [101, 202, *range(11, 25)]
READING = VehicleReading(state="ignition_only", rpm=0.0, broadcast_rpm=0.0)


def recipe() -> EepromRecipe:
    """The vehicle's own, with waits a test can sit through."""
    loaded = load_eeprom_recipe(RECIPE_PATH)
    pacing = loaded.pacing.model_copy(
        update={"request_timeout_seconds": 0.02, "retry_delay_seconds": 0.0}
    )
    return loaded.model_copy(update={"pacing": pacing})


def set_records(chip: bytes, values: dict[int, int]) -> bytes:
    out = bytearray(chip)
    for record, value in values.items():
        struct.pack_into(">H", out, 2 * record, value)
    return bytes(out)


def synthetic_chip() -> bytes:
    learned = {0: 120, 1: 122, 2: 230, 3: 201, 4: 202, 0x71: 0x0123}
    inverted = {0x78 + r: learned[r] ^ 0xFFFF for r in range(5)} | {0x72: 0x0123 ^ 0xFFFF}
    counters = {0x57 + k: value for k, value in enumerate(COUNTERS)}
    distance = {0x53: 0x0002, 0x54: 0x0010}  # 131,088 counts
    speed_page = {0x12: 0x5AF0}  # newest sample 40 km/h, then 120
    immobilizer = {0xF7: 0xBEEF, 0xFD: 0xCAFE, 0xFE: 0xF00D, 0xFF: 0xD1CE}
    vin = VIN.encode() + b"\0"
    identity = {0xE0 + k: int.from_bytes(vin[2 * k : 2 * k + 2], "big") for k in range(9)}
    return set_records(
        b"\xff" * 4096,
        learned | inverted | counters | distance | speed_page | immobilizer | identity | {7: 77},
    )


class EepromBus:
    """can0 with the ECM on it."""

    def __init__(self, chip: bytes | None = None) -> None:
        self.chip = synthetic_chip() if chip is None else chip
        self.session = 0x81
        #: Every request the ECM received.
        self.requests: list[bytes] = []
        self.closed = False
        self.vin: bytes | None = VIN.encode()
        self.counters: list[int] | None = COUNTERS
        #: Asked before each answer: ``False`` loses the request, a refusal code refuses it.
        self.on_request: Callable[[bytes], bool | int] = lambda _request: True
        #: What a block read answers, given its address and the chip's bytes there.
        self.on_block: Callable[[int, bytes], bytes] = lambda _at, data: data
        self._asked: bytes | None = None
        self._out: deque[can.Message] = deque()
        self._after_flow: list[bytes] = []

    # -- python-can's side --------------------------------------------------

    def set_filters(self, _filters: Any) -> None: ...

    def shutdown(self) -> None:
        self.closed = True

    def recv(self, timeout: float | None = None) -> can.Message | None:
        return self._out.popleft() if self._out else None

    def another_tester(self, arbitration_id: int) -> None:
        self._out.append(can.Message(arbitration_id=arbitration_id, data=b"\x01\x3e"))

    def send(self, message: can.Message) -> None:
        data = bytes(message.data)
        if data[0] >> 4 == 3:
            self._answer_frames(self._after_flow)
            self._after_flow = []
            return
        assert data[0] >> 4 == 0, "every request here fits one frame"
        request = data[1 : 1 + data[0]]
        self.requests.append(request)
        fate = self.on_request(request)
        if fate is False:
            return
        reply = bytes([0x7F, request[0], fate]) if fate is not True else self._answer(request)
        if len(reply) <= 7:
            self._answer_frames([bytes([len(reply)]) + reply])
            return
        self._answer_frames([struct.pack(">H", 0x1000 | len(reply)) + reply[:6]])
        rest = [reply[at : at + 7] for at in range(6, len(reply), 7)]
        self._after_flow = [bytes([0x20 | (n & 0xF)]) + c for n, c in enumerate(rest, start=1)]

    def _answer_frames(self, frames: list[bytes]) -> None:
        self._out.extend(
            can.Message(arbitration_id=RESPONSE_ID, data=f, is_extended_id=False) for f in frames
        )

    # -- the ECM's ----------------------------------------------------------

    def _answer(self, request: bytes) -> bytes:
        service, body = request[0], request[1:]
        if service == 0x10:
            if body == b"\xfb" and self.session == 0x81:
                return bytes([0x7F, 0x10, 0x12])  # `10 85` comes first
            self.session = body[0]
            return bytes([0x50]) + body
        if service == 0x09:
            return self._vehicle_information(body[0])
        if service != 0xA0 or self.session != 0xFB:
            return bytes([0x7F, service, 0x11])
        if self._asked != request:
            self._asked = request
            return bytes([0x7F, 0xA0, 0x23])
        self._asked = None
        return bytes([0xE0, body[0]]) + self._read(body[0], int.from_bytes(body[1:], "big"))

    def _read(self, function: int, at: int) -> bytes:
        if function == 0x82:
            return self.chip[2 * at : 2 * at + 2]
        if function == 0x92:
            return self.chip[at : at + 1]
        assert function == 0x93, f"0x{function:02X} would change the chip"
        return self.on_block(at, self.chip[at : at + 32])

    def _vehicle_information(self, info_type: int) -> bytes:
        if self.session != 0x81:
            return bytes([0x7F, 0x09, 0x11])
        if info_type == 0x02 and self.vin is not None:
            return b"\x49\x02\x01" + self.vin
        if info_type == 0x08 and self.counters is not None:
            values = b"".join(v.to_bytes(2, "big") for v in self.counters)
            return bytes([0x49, 0x08, len(self.counters)]) + values
        return bytes([0x7F, 0x09, 0x12])
