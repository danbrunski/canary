"""The fake ECM answers what the real program answers (W11).

Runs the ECM's own K-line dispatcher (``0x030714``) out of a real image in
:mod:`tests.sh2_interpreter`, checks it against the exchanges sniffed from the
truck, then holds :class:`tests.ram_table_builders.PatchedEcm` to it. Skipped
where the operator's images are not on the machine; the sniffed exchanges are
checked against the fake everywhere.
"""

from __future__ import annotations

import json

import pytest

from src.collection.kline import protocol as kp
from tests.ram_table_builders import KLINE_FIXTURE, PatchedEcm, flashed, spec
from tests.rom_fixtures import bench_conversion_tune, bench_ecu_image
from tests.sh2_interpreter import Sh2

EXCHANGES = [
    (bytes.fromhex(entry["request"]), bytes.fromhex(entry["reply"]))
    for entry in json.loads(KLINE_FIXTURE.read_text())["exchanges"]
]
DISPATCHER, TRANSMIT, REFUSE = 0x030714, 0x02FB7C, 0x034F34
START_UP_COPY = 0x0DE1A4
RX_LENGTH, RX_SID, RX_DATA, RX_CHECKSUM = 0xFFFF8000, 0xFFFF8003, 0xFFFF8005, 0xFFFF8104
REPLY = 0xFFFF810A


def patched() -> bytes:
    image = bench_conversion_tune()
    if image is None:
        pytest.skip("the operator's tuning ROM is not on this machine")
    return image


def serve(image: bytes, frame: bytes) -> tuple[bytes, dict[int, int]]:
    """The program's reply payload, and every byte it wrote outside its own workspace."""
    cpu, payload = Sh2(image), kp.decode_length_frame(frame)
    # The receiver files a frame in pieces: the checksum is not after the data.
    cpu.ram[RX_LENGTH], cpu.ram[RX_SID] = frame[0], payload[0]
    cpu.ram |= {RX_DATA + k: byte for k, byte in enumerate(payload[1:])}
    # Poison past the end, so an extra byte copied would show.
    cpu.ram |= {RX_DATA + k: 0xEE for k in range(len(payload) - 1, 200)}
    cpu.ram[RX_CHECKSUM] = frame[-1]
    sent: list[bytes] = []

    def transmit(at: Sh2) -> None:
        sent.append(bytes(at.load(REPLY + k, 1) for k in range((at.r[5] & 0xFF) - 1)))

    def refuse(at: Sh2) -> None:
        sent.append(bytes([0x7F, at.load(RX_SID, 1), at.r[5] & 0xFF]))

    cpu.stubs = {TRANSMIT: transmit, REFUSE: refuse}
    cpu.call(DISPATCHER)
    (reply,) = sent
    stack_and_reply = [*range(0xFFFF7F00, 0xFFFF8000), *range(0xFFFF8100, 0xFFFF8200)]
    own = set(stack_and_reply)
    return reply, {address: byte for address, byte in cpu.writes if address not in own}


def write_request(address: int, data: bytes) -> bytes:
    return kp.encode_length_frame(b"\xa1\x02" + address.to_bytes(4, "big") + data)


@pytest.mark.parametrize(("request_frame", "reply"), EXCHANGES, ids=["refused", "read", "identity"])
def test_the_program_reproduces_what_the_truck_answered(request_frame: bytes, reply: bytes) -> None:
    answered, written = serve(patched(), request_frame)
    assert kp.encode_length_frame(answered) == reply
    assert written == {}


def test_the_fake_gives_the_replies_the_truck_gave() -> None:
    ecm = PatchedEcm(flashed())
    ecm.poke(0, kp.decode_length_frame(EXCHANGES[1][1])[1:])
    assert [ecm(request) for request, _ in EXCHANGES] == [reply for _, reply in EXCHANGES]


@pytest.mark.parametrize("length", [1, 4, 29, 30, 57])
def test_a_write_changes_exactly_the_bytes_sent(length: int) -> None:
    address = 0xFFFFB260
    data = bytes((k * 7 + 3) & 0xFF for k in range(length))
    answered, written = serve(patched(), write_request(address, data))
    assert answered == b"\xe1"
    assert written == {address + k: byte for k, byte in enumerate(data)}
    ecm = PatchedEcm(flashed())
    assert ecm.answer(b"\xa1\x02" + address.to_bytes(4, "big") + data) == answered
    assert ecm.written == [(address, data)]


def test_the_factory_program_has_no_such_service() -> None:
    image = bench_ecu_image()
    if image is None:
        pytest.skip("the operator's bench read is not on this machine")
    answered, written = serve(image, write_request(0xFFFFB260, b"\x11"))
    assert (answered, written) == (b"\x7f\xa1\x11", {})


@pytest.mark.parametrize("marker_kept", [False, True])
def test_start_up_reloads_the_flashed_table_only_when_the_marker_is_gone(marker_kept: bool) -> None:
    """The program's own start-up routine, against the fake's ``restart``."""
    image, live = patched(), bytes(0x800)
    window, marker = spec().window, spec().restart_marker
    cpu = Sh2(image)
    held = marker.loaded_value if marker_kept else 0
    cpu.ram |= {marker.address + k: byte for k, byte in enumerate(held.to_bytes(4, "big"))}
    cpu.ram |= {window.address + k: byte for k, byte in enumerate(live)}
    cpu.call(START_UP_COPY)

    slot = image[0xE0000 : 0xE0000 + window.size]
    after = bytes(cpu.load(window.address + k, 1) for k in range(window.size))
    assert after == (live if marker_kept else slot)
    assert cpu.load(marker.address, 4) == marker.loaded_value

    ecm = PatchedEcm(live)
    ecm.poke(marker.address, held.to_bytes(4, "big"))
    ecm.restart(slot)
    assert ecm.table == after
