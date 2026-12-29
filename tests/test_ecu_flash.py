"""W10 step B: the authorized ECU flash transport, against an in-memory ECU.

A :class:`FakeEcu` models the npkern command subset over a 1 MiB flash with the
real SH7058 erase geometry; it is driven directly (:class:`FakeLink`), through
the CAN byte-pipe (:class:`FakeBus` + :class:`CanKernelLink`) and through the
K-line framing (:class:`FakeTransport` + :class:`SciKernelLink`), so the framing,
the flash command sequence, the read-back verify, the live target resolution and
the K-line entry are all exercised with no serial port, CAN controller or ECU.
"""

from __future__ import annotations

import errno
import itertools
from types import SimpleNamespace
from typing import Any

import pytest

from src.analysis.rom_map import MapSelectorSpec, load_rom_map
from src.control.ecu_flash import (
    CAN_RESYNC_BYTE,
    CAN_RESYNC_LENGTH,
    KERNEL_INTER_REQUEST_S,
    NPKERN_PAGE_SIZE,
    SCI_KERNEL_BAUD,
    SCI_MAX_READ_STEP,
    CanKernelLink,
    FlashCompare,
    FlashSector,
    FlashWriter,
    KernelFlashError,
    KernelLink,
    SciKernelLink,
    cks_add8,
    crc16,
    decode_frame,
    encode_frame,
    kernel_present,
    open_can_kernel_link,
    open_sci_kernel_link,
    read_pointer_be32,
    read_region,
    reset_ecu,
    resolve_flash_plan,
    upload_kernel,
)
from src.control.nonvolatile_write import AuthorizedBlockWriter
from tests.ecu_flash_builders import (
    KEY,
    FakeBus,
    FakeEcu,
    FakeLink,
    FakeTransport,
    blank_image,
    erase_sectors,
    populated_image,
)
from tests.rom_fixtures import PROFILE


def _shipped_selector() -> MapSelectorSpec:
    """The N50 map selector, from the vehicle's rom_map rather than a literal here."""
    selector = load_rom_map(PROFILE).map_selector
    assert selector is not None, "the shipped rom_map must declare a map_selector"
    return selector


SELECTOR = _shipped_selector()


# --------------------------------------------------------------------------- framing


def test_encode_decode_roundtrip_small_and_extended() -> None:
    for payload in (
        b"\x81",
        b"\x23\x00\xa1\x69\x30",
        bytes(range(100)),
        bytes([0xBC, 0x02]) + b"\x00" * 131,
    ):
        assert decode_frame(encode_frame(payload)) == payload
    # A 1..63 byte payload is the single-length form; 64+ uses the extended form.
    assert encode_frame(b"\x81")[0] == 0x01
    assert encode_frame(bytes(64))[0] == 0x00


def test_decode_frame_rejects_a_bad_checksum() -> None:
    frame = bytearray(encode_frame(b"\x81"))
    frame[-1] ^= 0xFF
    with pytest.raises(KernelFlashError, match="checksum"):
        decode_frame(bytes(frame))


def test_cks_add8_uses_end_around_carry() -> None:
    assert cks_add8(b"\xff\x02") == 0x02  # 0xFF + 0x02 = 0x101 -> +1 -> 0x02
    assert cks_add8(b"\x01\x02\x03") == 0x06
    assert cks_add8(b"") == 0x00


# --------------------------------------------------------------------------- kernel ops


def test_read_region_spans_multiple_requests() -> None:
    image = blank_image()
    image[0x8000:0x8080] = bytes((i * 7) & 0xFF for i in range(0x80))
    link = FakeLink(FakeEcu(bytes(image), erase_sectors()))
    assert read_region(link, 0x8000, 0x80) == bytes(image[0x8000:0x8080])
    assert all(payload[4] <= 48 for payload in link.log)  # within the single-frame limit


def test_read_pointer_is_big_endian() -> None:
    image = blank_image()
    image[SELECTOR.offset : SELECTOR.offset + 4] = (0x0000A169).to_bytes(4, "big")
    link = FakeLink(FakeEcu(bytes(image), erase_sectors()))
    assert read_pointer_be32(link, SELECTOR.offset) == 0x00A169


def test_kernel_present_and_reset() -> None:
    ecu = FakeEcu(bytes(blank_image()), erase_sectors())
    link = FakeLink(ecu)
    assert kernel_present(link) is True
    reset_ecu(link)
    assert ecu.reset_count == 1


# --------------------------------------------------------------------------- the plan


def test_resolve_stock_pointer_flashes_the_calibration_sector() -> None:
    rom_map = load_rom_map(PROFILE)
    image = blank_image()
    image = populated_image()
    link = FakeLink(FakeEcu(bytes(image), erase_sectors()))
    plan = resolve_flash_plan(link, rom_map=rom_map, image=bytes(image))
    assert [s.index for s in plan] == [8]
    assert plan[0].start == 0x08000
    assert plan[0].length == 0x18000


def test_resolve_patched_pointer_flashes_map_slot_then_calibration() -> None:
    rom_map = load_rom_map(PROFILE)
    image = populated_image(patched=True)
    link = FakeLink(FakeEcu(bytes(image), erase_sectors()))
    plan = resolve_flash_plan(link, rom_map=rom_map, image=bytes(image))
    assert [s.index for s in plan] == [15, 8]  # map slot first, then checksum sector


def test_resolve_refuses_an_unclassified_selector() -> None:
    rom_map = load_rom_map(PROFILE)
    image = blank_image()
    image[SELECTOR.offset : SELECTOR.offset + 4] = (0x00DEAD00).to_bytes(4, "big")
    link = FakeLink(FakeEcu(bytes(image), erase_sectors()))
    with pytest.raises(KernelFlashError, match="unclassified"):
        resolve_flash_plan(link, rom_map=rom_map, image=bytes(image))


def test_resolve_refuses_a_mismatched_image_size() -> None:
    rom_map = load_rom_map(PROFILE)
    link = FakeLink(FakeEcu(bytes(blank_image()), erase_sectors()))
    with pytest.raises(KernelFlashError, match="bytes"):
        resolve_flash_plan(link, rom_map=rom_map, image=b"\x00" * 16)


# --------------------------------------------------------------------------- the writer


def _edited_sector(index: int = 8) -> tuple[FakeEcu, FlashSector]:
    start, end = erase_sectors()[index]
    image = blank_image()
    image[start : start + 0x400] = bytes((i * 3) & 0xFF for i in range(0x400))
    ecu = FakeEcu(b"\x00" * len(image), erase_sectors())  # stock memory differs from the edit
    return ecu, FlashSector(index=index, start=start, data=bytes(image[start : end + 1]))


def _writer(link: Any) -> FlashWriter:
    rom_map = load_rom_map(PROFILE)
    compare = FlashCompare(link, prove_at=rom_map.checksums.sum_offset)
    if isinstance(link, FakeLink):
        link.log.clear()  # the proof only reads; the tests look at what follows it
    return FlashWriter(link, rom_map=rom_map, page_size=NPKERN_PAGE_SIZE, compare=compare)


def test_write_sector_erases_programs_and_verifies() -> None:
    ecu, sector = _edited_sector()
    _writer(FakeLink(ecu)).write_sector(sector)
    assert bytes(ecu.mem[sector.start : sector.start + sector.length]) == sector.data
    assert ecu.reset_count == 0  # the writer never resets


def test_writer_is_an_authorized_block_writer() -> None:
    ecu, sector = _edited_sector()
    writer = _writer(FakeLink(ecu))
    # Type-checked: step C hands this to nonvolatile_write.execute_authorized_blocks.
    seam: AuthorizedBlockWriter[FlashSector] = writer
    assert seam is writer
    writer(object(), 0, sector)  # AuthorizedBlockWriter.__call__
    assert bytes(ecu.mem[sector.start : sector.start + sector.length]) == sector.data


def test_write_sector_raises_and_never_resets_on_a_bad_readback() -> None:
    ecu, sector = _edited_sector()
    ecu.corrupt[sector.start + 0x200] = 0x5A  # flip a byte as it is programmed
    with pytest.raises(KernelFlashError, match="differs from the image at 0x008200 .5A != 00."):
        _writer(FakeLink(ecu)).write_sector(sector)
    assert ecu.reset_count == 0


def test_a_partial_sector_is_refused_before_anything_is_erased() -> None:
    # Erase is per whole block: 1 KiB of data for block 8 would erase 96 KiB and
    # program 1 KiB. Refused before the first request, so the flash is untouched.
    ecu = FakeEcu(b"\x00" * len(blank_image()), erase_sectors())
    link = FakeLink(ecu)
    sector = FlashSector(index=8, start=0x8000, data=b"\x11" * 0x400)
    with pytest.raises(KernelFlashError, match="whole erase block"):
        _writer(link).write_sector(sector)
    assert link.log == []
    assert bytes(ecu.mem[0x8000:0x20000]) == b"\x00" * 0x18000


def test_a_sector_at_the_wrong_start_is_refused() -> None:
    ecu = FakeEcu(b"\x00" * len(blank_image()), erase_sectors())
    link = FakeLink(ecu)
    sector = FlashSector(index=8, start=0x8080, data=b"\x11" * 0x18000)
    with pytest.raises(KernelFlashError, match="whole erase block"):
        _writer(link).write_sector(sector)
    assert link.log == []


def test_an_unknown_erase_block_is_refused() -> None:
    link = FakeLink(FakeEcu(bytes(blank_image()), erase_sectors()))
    with pytest.raises(KernelFlashError, match="not in the rom_map"):
        _writer(link).write_sector(FlashSector(index=99, start=0, data=b""))
    assert link.log == []


@pytest.mark.parametrize("page_size", [64, 256])
def test_a_page_size_the_kernel_cannot_take_is_refused_at_construction(page_size: int) -> None:
    # npkern accepts only 128-byte pages; any other size would be refused page by
    # page *after* the erase, leaving the sector blank.
    link = FakeLink(FakeEcu(bytes(blank_image()), erase_sectors()))
    compare = FlashCompare(link, prove_at=0x9598)
    link.log.clear()
    with pytest.raises(KernelFlashError, match="kernel's 128"):
        FlashWriter(link, rom_map=load_rom_map(PROFILE), page_size=page_size, compare=compare)
    assert link.log == []


def test_erase_is_refused_without_unprotect() -> None:
    # The FakeEcu refuses flash sub-commands until unprotect; the writer always
    # sends FLREQ + unprotect first, so a plain erase call (bypassing it) fails.
    ecu, sector = _edited_sector()
    link = FakeLink(ecu)
    assert link.xfer(bytes([0xBC, 0x01, 8]))[:1] == b"\x7f"


def test_blank_pages_are_left_as_the_erase_made_them() -> None:
    # 0x400 bytes of the edit are not blank: 8 pages of the sector's 768.
    ecu, sector = _edited_sector()
    link = FakeLink(ecu)
    _writer(link).write_sector(sector)
    assert sum(sent[:2] == b"\xbc\x02" for sent in link.log) == 8
    assert bytes(ecu.mem[sector.start : sector.start + sector.length]) == sector.data


def test_a_blank_page_that_did_not_erase_is_still_caught() -> None:
    # Skipped pages are never sent, so only the compare of the sector sees them.
    class StuckBit(FakeEcu):
        def _flash(self, payload: bytes) -> bytes:
            reply = super()._flash(payload)
            if payload[1] == 0x01:
                self.mem[0x1F000] = 0xFE
            return reply

    ecu, sector = _edited_sector()
    stuck = StuckBit(bytes(ecu.mem), erase_sectors())
    with pytest.raises(KernelFlashError, match="at 0x01F000 .FE != FF."):
        _writer(FakeLink(stuck)).write_sector(sector)


# --------------------------------------------------------------- the CRC compare


@pytest.mark.parametrize(
    ("data", "expected"),
    [(b"123456789", 0x4B67), (b"\xff" * 256, 0x18F0), (bytes(range(256)), 0x2511)],
)
def test_crc16_is_the_kernels(data: bytes, expected: int) -> None:
    # From npkern's own crc.c, compiled and run on the laptop (2026-12-29). The
    # bench ECM then accepted this function's CRCs for its whole 1 MiB.
    assert crc16(data) == expected


def test_the_compare_finds_the_span_that_differs() -> None:
    ecu, sector = _edited_sector()
    ecu.mem[sector.start : sector.start + sector.length] = sector.data
    compare = FlashCompare(FakeLink(ecu), prove_at=0x9598)
    assert compare.holds(sector.start, sector.data)
    ecu.mem[sector.start + 0x1234] ^= 0x01
    assert compare.first_difference(sector.start, sector.data) == sector.start + 0x1000
    assert not compare.holds(sector.start, sector.data)


def test_a_range_the_crc_cannot_address_is_read_instead() -> None:
    ecu, sector = _edited_sector()
    ecu.mem[sector.start : sector.start + sector.length] = sector.data
    compare = FlashCompare(FakeLink(ecu), prove_at=0x9598)
    assert compare.holds(sector.start + 3, sector.data[3:50])
    assert not compare.holds(sector.start + 3, sector.data[3:49] + b"\x00")
    with pytest.raises(KernelFlashError, match="not whole 1024-byte spans"):
        compare.first_difference(sector.start + 3, sector.data[3:50])


@pytest.mark.parametrize(("answer", "says"), [(True, "accepts altered"), (False, "rejects the")])
def test_a_compare_that_cannot_tell_the_difference_is_never_had(answer: bool, says: str) -> None:
    # One that always agreed would plan nothing and verify everything.
    ecu = FakeEcu(bytes(populated_image()), erase_sectors())
    ecu.crc_always = answer
    with pytest.raises(KernelFlashError, match=says):
        FlashCompare(FakeLink(ecu), prove_at=0x9598)


def test_a_kernel_without_the_crc_command_is_an_error_not_a_difference() -> None:
    class Older(FakeEcu):
        def _crc_compare(self, payload: bytes) -> bytes:
            return b"\x7f\xbe\x12"

    ecu = Older(bytes(populated_image()), erase_sectors())
    with pytest.raises(KernelFlashError, match="CRC compare @0x009400 failed: 7f be 12"):
        FlashCompare(FakeLink(ecu), prove_at=0x9598)


# ------------------------------------------------------------ the links end to end


def test_full_write_over_the_can_byte_pipe() -> None:
    ecu, sector = _edited_sector()
    link = CanKernelLink(FakeBus(ecu), sleep=lambda _: None)  # type: ignore[arg-type]
    assert kernel_present(link) is True
    _writer(link).write_sector(sector)  # exercises extended 134-byte frames
    assert bytes(ecu.mem[sector.start : sector.start + sector.length]) == sector.data


def test_full_write_over_the_sci_framing() -> None:
    ecu, sector = _edited_sector()
    link = SciKernelLink(FakeTransport(ecu), inter_request_s=0.0, sleep=lambda _: None)  # type: ignore[arg-type]
    _writer(link).write_sector(sector)
    assert bytes(ecu.mem[sector.start : sector.start + sector.length]) == sector.data


def _queue_full() -> Exception:
    failed = RuntimeError("Failed to transmit: No buffer space available")
    failed.error_code = errno.ENOBUFS  # type: ignore[attr-defined]  # as python-can sets it
    return failed


def test_a_full_send_queue_is_waited_out_not_lost() -> None:
    # can0 queues 10 frames and a page is 20. The frame python-can refused was
    # never sent, so the request must still arrive whole and once.
    class Full(FakeBus):
        refusals = 0

        def send(self, message: Any) -> None:
            Full.refusals += 1
            if Full.refusals % 3:
                raise _queue_full()
            super().send(message)

    ecu, sector = _edited_sector()
    link = CanKernelLink(Full(ecu), sleep=lambda _: None)  # type: ignore[arg-type]
    _writer(link).write_sector(sector)
    assert bytes(ecu.mem[sector.start : sector.start + sector.length]) == sector.data


def test_a_send_queue_that_never_drains_is_reported() -> None:
    class Stuck(FakeBus):
        def send(self, message: Any) -> None:
            raise _queue_full()

    bus: Any = Stuck(FakeEcu(bytes(blank_image()), erase_sectors()))
    link = CanKernelLink(bus, sleep=lambda _: None)
    with pytest.raises(KernelFlashError, match="send queue stayed full"):
        link.xfer(b"\x81")


@pytest.mark.parametrize("bus", ["kline", "can"])
def test_a_link_waits_out_response_pending(bus: str) -> None:
    class PendingOnce(FakeEcu):
        def __init__(self, *a: Any, **k: Any) -> None:
            super().__init__(*a, **k)
            self.requests = 0

        def replies(self, payload: bytes) -> list[bytes]:
            self.requests += 1
            if payload[0] == 0x23 and self.requests == 1:
                # responsePending, then the real reply -- no second request.
                return [b"\x7f\x23\x78", self.handle(payload)]
            return super().replies(payload)

    ecu = PendingOnce(bytes(blank_image()), erase_sectors())
    link: KernelLink = (
        CanKernelLink(FakeBus(ecu), sleep=lambda _: None)  # type: ignore[arg-type]
        if bus == "can"
        else SciKernelLink(FakeTransport(ecu), inter_request_s=0.0, sleep=lambda _: None)  # type: ignore[arg-type]
    )
    assert read_region(link, 0x8000, 4) == b"\xff\xff\xff\xff"
    assert ecu.requests == 1  # the link kept reading; it did not resend


# --------------------------------------------------------------- the K-line entry


class RecordingEcu(FakeEcu):
    def __init__(self, *a: Any, **k: Any) -> None:
        super().__init__(*a, **k)
        self.seen: list[bytes] = []

    def handle(self, payload: bytes) -> bytes:
        self.seen.append(payload)
        return super().handle(payload)


def _upload(transport: FakeTransport, *, sign: bytes = KEY) -> None:
    upload_kernel(
        transport,  # type: ignore[arg-type]
        kernel_bytes=b"\xde\xad\xbe\xef" * 16,  # 64 bytes -> two 32-byte upload blocks
        encrypt_kernel=lambda b: (b, sum(b) & 0xFFFF),
        sign_seed=lambda seed: sign,
        security_levels=(0x01, 0x03),
        boot_delay_seconds=0.0,
        inter_request_s=0.0,
        sleep=lambda _: None,
    )


def test_upload_then_open_the_sci_link() -> None:
    transport = FakeTransport(FakeEcu(bytes(blank_image()), erase_sectors()))
    _upload(transport)
    assert transport.bauds == []  # the upload never re-times the line
    link = open_sci_kernel_link(transport, sleep=lambda _: None)  # type: ignore[arg-type]
    assert transport.bauds == [SCI_KERNEL_BAUD]
    assert kernel_present(link) is True


def test_upload_never_talks_to_the_kernel_or_the_flash() -> None:
    # Which bus the running kernel answers on depends on its build, so the
    # upload stops at the RAMjump; and nothing in the entry may touch flash.
    ecu = RecordingEcu(bytes(blank_image()), erase_sectors())
    _upload(FakeTransport(ecu))
    assert [p[:2] for p in ecu.seen] == [
        b"\x27\x01",
        b"\x27\x02",
        b"\x34\x80",
        b"\x36\x00",
        b"\x36\x00",
        b"\x37" + bytes([(sum(b"\xde\xad\xbe\xef" * 16) >> 8) & 0xFF]),
        b"\xbf\x00",
        b"\xbf\x01",
    ]
    assert not any(p[0] in (0x81, 0xBC) for p in ecu.seen)


def test_a_patched_program_is_entered_at_its_own_level() -> None:
    """canary-0750 after its first conversion, 2026-12-29: ``27 01`` was refused
    ``7F 27 11`` and the revert could not start."""
    ecu = RecordingEcu(bytes(blank_image()), erase_sectors())
    ecu.seed_level = 0x03
    _upload(FakeTransport(ecu))
    assert [p[:2] for p in ecu.seen[:4]] == [b"\x27\x01", b"\x27\x03", b"\x27\x04", b"\x34\x80"]


def test_an_ecm_serving_no_listed_level_is_refused_by_name() -> None:
    ecu = RecordingEcu(bytes(blank_image()), erase_sectors())
    ecu.seed_level = 0x05
    with pytest.raises(KernelFlashError, match=r"27 01 -> 7f 27 11, 27 03 -> 7f 27 11"):
        _upload(FakeTransport(ecu))


def test_a_refusal_about_the_ecms_state_is_not_answered_with_another_level() -> None:
    # 7F 27 36: too many attempts. The level was served, so the next is not asked.
    class Locked(RecordingEcu):
        def handle(self, payload: bytes) -> bytes:
            super().handle(payload)
            return b"\x7f\x27\x36"

    ecu = Locked(bytes(blank_image()), erase_sectors())
    with pytest.raises(KernelFlashError, match="27 01 -> 7f 27 36"):
        _upload(FakeTransport(ecu))
    assert [p[:2] for p in ecu.seen] == [b"\x27\x01"]


def test_upload_waits_out_the_boot_delay() -> None:
    ecu = FakeEcu(bytes(blank_image()), erase_sectors())
    ecu.boot_delay = 2  # first two 27 01 return 7F 27 37
    _upload(FakeTransport(ecu))


def test_upload_raises_on_a_rejected_key() -> None:
    ecu = RecordingEcu(bytes(blank_image()), erase_sectors())
    with pytest.raises(KernelFlashError, match="key rejected"):
        _upload(FakeTransport(ecu), sign=b"\x00\x00\x00\x00")
    assert not any(p[0] == 0x34 for p in ecu.seen)  # stopped before the download


class SilentTransport(FakeTransport):
    """A K-line line with nothing on it: every read times out."""

    def send_frame(self, frame: bytes) -> None:
        pass

    def read_frame(self, kind: str, timeout: float) -> bytes:
        raise RuntimeError("0 of 1 bytes within 0.800 s")  # as KlineTimeoutError


def test_open_sci_link_puts_the_speed_back_when_no_kernel_answers() -> None:
    transport = SilentTransport(FakeEcu(bytes(blank_image()), erase_sectors()))
    with pytest.raises(KernelFlashError, match="no SCI kernel"):
        open_sci_kernel_link(transport, sleep=lambda _: None)  # type: ignore[arg-type]
    assert transport.bauds == [SCI_KERNEL_BAUD, 10400]
    assert transport.baud == 10400


def test_open_the_can_link() -> None:
    link = open_can_kernel_link(
        FakeBus(FakeEcu(bytes(blank_image()), erase_sectors())),  # type: ignore[arg-type]
        sleep=lambda _: None,
    )
    assert isinstance(link, CanKernelLink)
    assert read_region(link, 0x8000, 4) == b"\xff\xff\xff\xff"


def test_the_can_link_asks_only_for_the_kernels_frames() -> None:
    # A vehicle's bus carries a thousand frames a second from other modules.
    bus: Any = FakeBus(FakeEcu(bytes(blank_image()), erase_sectors()))
    open_can_kernel_link(bus, sleep=lambda _: None)
    assert bus.filters == [{"can_id": 0x7E8, "can_mask": 0x7FF, "extended": False}]


#: What the daemon put on the kernel's id after a restart, in the order the bench
#: heard it (2026-12-29): the VIN request, then Mode 01 polls.
POLLING = ("0209020000000000", "0206000000000000", "0201110000000000", "07010C040D0E1015")


@pytest.mark.parametrize(
    "stuck_on",
    [
        pytest.param([bytes.fromhex(f) for f in POLLING], id="polling"),
        pytest.param([b"\x02\x09\x02"], id="one VIN request"),
        # The longest header the parser knows, then the longest data.
        pytest.param([b"\x04\x80\x10\xfc\xff"], id="the longest message there is"),
        pytest.param([b"\x07" + encode_frame(b"\x3e" + bytes(133))[:7]], id="a cut-off request"),
    ],
)
def test_a_kernel_stuck_in_half_a_message_is_freed(stuck_on: list[bytes]) -> None:
    """It has no timeout, so on the bench eight tries at StartCommunication all
    went unanswered until filler ended the message it was waiting for."""
    bus: Any = FakeBus(FakeEcu(bytes(blank_image()), erase_sectors()))
    for data in stuck_on:
        bus.send(SimpleNamespace(data=data))
    before = bytes(bus.ecu.mem)
    stuck = CanKernelLink(bus, sleep=lambda _: None, clock=itertools.count(0, 0.001).__next__)
    assert kernel_present(stuck) is False

    link = open_can_kernel_link(bus, sleep=lambda _: None, clock=itertools.count(0, 0.001).__next__)

    assert read_region(link, 0x8000, 4) == b"\xff\xff\xff\xff"
    assert bytes(bus.ecu.mem) == before and not bus.ecu.unprotected


def test_a_kernel_that_answers_is_sent_no_filler() -> None:
    bus: Any = FakeBus(FakeEcu(bytes(blank_image()), erase_sectors()))
    sent: list[bytes] = []
    send = bus.send

    def recorded(message: Any) -> None:
        sent.append(bytes(message.data))
        send(message)

    bus.send = recorded
    open_can_kernel_link(bus, sleep=lambda _: None)
    assert sent == [b"\x03\x01\x81\x82"]


def test_the_filler_outlasts_any_message_and_cannot_begin_one() -> None:
    assert CAN_RESYNC_LENGTH >= 4 + 255 + 1
    assert CAN_RESYNC_BYTE & 0xC0 == 0x40


def test_open_can_link_raises_when_no_kernel_answers() -> None:
    class QuietBus:
        def send(self, message: Any) -> None:
            pass

        def recv(self, timeout: float = 0) -> None:
            return None

        def set_filters(self, filters: Any) -> None:
            pass

    ticks = iter(range(10_000))
    with pytest.raises(KernelFlashError, match="no CAN kernel"):
        open_can_kernel_link(
            QuietBus(),  # type: ignore[arg-type]
            sleep=lambda _: None,
            clock=lambda: float(next(ticks)),
        )


class SilentLink:
    """A link whose ECM never answers, raising as a real K-line transport does."""

    kind = "kline"
    max_read_step = SCI_MAX_READ_STEP

    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def xfer(self, payload: bytes, timeout: float = 0.8) -> bytes:
        self.sent.append(payload)
        # src.collection.kline.transport.KlineTimeoutError is a RuntimeError.
        raise RuntimeError("0 of 1 bytes within 0.600 s")

    def close(self) -> None:
        pass


def test_reset_tolerates_the_silence_that_follows_it() -> None:
    # After SID 11 the ECM is rebooting, so the SCI path times out. That is the
    # expected outcome, not a failure: reset must not raise on it.
    link = SilentLink()
    reset_ecu(link)
    assert link.sent == [b"\x11"]


def test_kernel_present_is_false_on_a_timeout() -> None:
    assert kernel_present(SilentLink()) is False


# --- the measured read path (W10, bench 2026-12-28) --------------------------


def test_a_long_read_uses_the_extended_header_and_lands_byte_exact() -> None:
    # 240 bytes of data + the service byte + the echoed address is 244, past the
    # 63-byte single-length header. Reading that form is what lifts a read from
    # 59 to 240 bytes a request; before it, read_frame stopped at 59.
    image = blank_image()
    image[0x8000:0x8100] = bytes((i * 11) & 0xFF for i in range(0x100))
    ecu = FakeEcu(bytes(image), erase_sectors())
    link = SciKernelLink(FakeTransport(ecu), inter_request_s=0.0, sleep=lambda _: None)  # type: ignore[arg-type]
    assert read_region(link, 0x8000, 240, step=240) == bytes(image[0x8000:0x80F0])
    assert len(ecu.seen_steps) == 1 and ecu.seen_steps[0] == 240


def test_read_region_defaults_to_each_links_own_measured_step() -> None:
    # Each was measured on its own bus (the CAN byte-pipe ran at 48 until 240 had
    # been read clean there too). One bus's number must not become the other's.
    assert SciKernelLink.max_read_step == SCI_MAX_READ_STEP == 240
    assert CanKernelLink.max_read_step == 240
    ecu = FakeEcu(bytes(blank_image()), erase_sectors())
    sci = SciKernelLink(FakeTransport(ecu), inter_request_s=0.0, sleep=lambda _: None)  # type: ignore[arg-type]
    read_region(sci, 0x8000, 300)
    assert ecu.seen_steps == [240, 60]

    can_ecu = FakeEcu(bytes(blank_image()), erase_sectors())
    can = CanKernelLink(FakeBus(can_ecu), sleep=lambda _: None)  # type: ignore[arg-type]
    read_region(can, 0x8000, 500)
    assert can_ecu.seen_steps == [240, 240, 20]


@pytest.mark.parametrize("step", [0, 252, 1000])
def test_read_region_refuses_a_step_npkern_cannot_serve(step: int) -> None:
    link = FakeLink(FakeEcu(bytes(blank_image()), erase_sectors()))
    with pytest.raises(KernelFlashError, match="npkern's 1..251"):
        read_region(link, 0x8000, 64, step=step)
    assert link.log == []


def test_the_kernel_link_does_not_inherit_the_stock_apps_gap() -> None:
    # The regression this encodes: SciKernelLink used to sleep the vehicle
    # profile's p3_min_ms (55 ms) before every request, including to the kernel,
    # which does not need it -- 83% of a 135 s read-back was that sleep.
    assert KERNEL_INTER_REQUEST_S == 0.001
    ecu = FakeEcu(bytes(blank_image()), erase_sectors())
    transport = FakeTransport(ecu)
    napped: list[float] = []
    link = open_sci_kernel_link(
        transport,  # type: ignore[arg-type]
        sleep=napped.append,
    )
    read_region(link, 0x8000, 48)
    assert transport.profile.timing.p3_min_ms == 55.0  # the stock app's gap exists
    assert 0.055 not in napped  # and the kernel link never pays it
    assert napped.count(KERNEL_INTER_REQUEST_S) >= 1


def test_the_entry_pays_the_gap_it_is_given_not_the_profiles() -> None:
    # The profile's 55 ms before each of 124 upload blocks was half of a 14 s
    # bring-up; the bench ECM takes the kernel as fast at 5 ms as at 2.
    ecu = FakeEcu(bytes(blank_image()), erase_sectors())
    napped: list[float] = []
    upload_kernel(
        FakeTransport(ecu),  # type: ignore[arg-type]
        kernel_bytes=b"\x00" * 32,
        encrypt_kernel=lambda b: (b, 0),
        sign_seed=lambda seed: KEY,
        security_levels=(0x01, 0x03),
        boot_delay_seconds=0.0,
        inter_request_s=0.005,
        sleep=napped.append,
    )
    assert napped.count(0.005) >= 5  # one per entry request
    assert 0.055 not in napped


def test_a_kernel_link_cannot_be_built_without_saying_which_side_it_talks_to() -> None:
    with pytest.raises(TypeError, match="inter_request_s"):
        SciKernelLink(FakeTransport(FakeEcu(bytes(blank_image()), erase_sectors())))  # type: ignore[call-arg,arg-type]


def test_a_rom_map_without_a_selector_cannot_be_flashed() -> None:
    # The selector is geometry and comes from vehicle data. A map that does not
    # state it cannot say which calibration the ECM reads, so it is refused
    # rather than flashed against an address typed into a tool.
    rom_map = load_rom_map(PROFILE).model_copy(update={"map_selector": None})
    link = FakeLink(FakeEcu(bytes(blank_image()), erase_sectors()))
    with pytest.raises(KernelFlashError, match="no map_selector"):
        resolve_flash_plan(link, rom_map=rom_map, image=bytes(blank_image()))
    assert link.log == []  # refused before reading anything


def test_the_shipped_map_selector_matches_what_the_bench_reported() -> None:
    # Pins the geometry the bench run resolved against (2026-12-28).
    selector = load_rom_map(PROFILE).map_selector
    assert selector is not None
    assert (selector.offset, selector.stock_pointer, selector.patched_pointer) == (
        0x055EC4,
        0x00A169,
        0xFFFFB260,
    )
    assert selector.confidence == "verified"


# --- the image must be built for the ECM in front of you (W10 D) -------------


def test_a_stock_layout_image_is_refused_on_a_patched_ecm() -> None:
    """The quiet, bad one: the ECM would come up reading erased flash as its map.

    A calibration flash does not write the selector, so a patched ECM keeps
    reading the block-15 map slot. Flashing a stock-layout image writes that
    slot from bytes the image never populated.
    """
    rom_map = load_rom_map(PROFILE)
    image = populated_image()  # stock layout
    ecu_image = bytearray(image)
    ecu_image[SELECTOR.offset : SELECTOR.offset + 4] = SELECTOR.patched_pointer.to_bytes(4, "big")
    link = FakeLink(FakeEcu(bytes(ecu_image), erase_sectors()))
    with pytest.raises(KernelFlashError, match="built for a stock ECM"):
        resolve_flash_plan(link, rom_map=rom_map, image=bytes(image))
    assert not any(entry[0] == 0xBC for entry in link.log)  # nothing was erased


def test_a_patched_image_is_refused_on_a_stock_ecm() -> None:
    """The useless direction: the tune would sit in a slot the ECM never reads."""
    rom_map = load_rom_map(PROFILE)
    image = populated_image(patched=True)
    ecu_image = bytearray(image)
    ecu_image[SELECTOR.offset : SELECTOR.offset + 4] = SELECTOR.stock_pointer.to_bytes(4, "big")
    link = FakeLink(FakeEcu(bytes(ecu_image), erase_sectors()))
    with pytest.raises(KernelFlashError, match="built for a patched ECM"):
        resolve_flash_plan(link, rom_map=rom_map, image=bytes(image))


def test_an_image_whose_block_was_never_populated_is_refused() -> None:
    # Independent of the layout check: an image can carry the right selector and
    # still have never had that block written.
    rom_map = load_rom_map(PROFILE)
    image = populated_image(patched=True)
    start, end = erase_sectors()[15]
    image[start : end + 1] = b"\xff" * (end + 1 - start)
    link = FakeLink(FakeEcu(bytes(image), erase_sectors()))
    with pytest.raises(KernelFlashError, match="erase block 15 .* are entirely erased"):
        resolve_flash_plan(link, rom_map=rom_map, image=bytes(image))


def test_the_selector_is_in_neither_block_a_calibration_flash_writes() -> None:
    """Why the image's own selector word is trustworthy as a layout statement.

    If a flash could rewrite the selector, the image's copy would be what the
    ECM reads *next*, not a statement about what it reads now, and the whole
    comparison above would be backwards.
    """
    rom_map = load_rom_map(PROFILE)
    selector = rom_map.map_selector
    assert selector is not None
    for index in (8, 15):
        start, end = erase_sectors()[index]
        assert not (start <= selector.offset <= end), index
