"""W10 step B: the authorized ECU flash transport, against an in-memory ECU.

A :class:`FakeEcu` models the npkern command subset over a 1 MiB flash with the
real SH7058 erase geometry; it is driven directly (:class:`FakeLink`), through
the CAN byte-pipe (:class:`FakeBus` + :class:`CanKernelLink`) and through the
K-line framing (:class:`FakeTransport` + :class:`SciKernelLink`), so the framing,
the flash command sequence, the read-back verify, the live target resolution and
the K-line entry are all exercised with no serial port, CAN controller or ECU.
"""

from __future__ import annotations

from collections import deque
from types import SimpleNamespace
from typing import Any

import pytest

from src.analysis.rom_map import MapSelectorSpec, load_rom_map
from src.control.ecu_flash import (
    CAN_RESPONSE_ID,
    KERNEL_INTER_REQUEST_S,
    NPKERN_PAGE_SIZE,
    SCI_KERNEL_BAUD,
    SCI_MAX_READ_STEP,
    CanKernelLink,
    FlashSector,
    FlashWriter,
    KernelFlashError,
    SciKernelLink,
    _chunks,
    cks_add8,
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
    verify_region,
)
from src.control.nonvolatile_write import AuthorizedBlockWriter
from tests.rom_fixtures import PROFILE


def _shipped_selector() -> MapSelectorSpec:
    """The N50 map selector, from the vehicle's rom_map rather than a literal here."""
    selector = load_rom_map(PROFILE).map_selector
    assert selector is not None, "the shipped rom_map must declare a map_selector"
    return selector


SELECTOR = _shipped_selector()
SEED = b"\x11\x22\x33\x44"
KEY = b"\xaa\xbb\xcc\xdd"


# --------------------------------------------------------------------------- the fake ECU


class FakeEcu:
    """A 1 MiB flash answering the npkern/entry command subset."""

    def __init__(self, image: bytes, sectors: dict[int, tuple[int, int]]) -> None:
        self.mem = bytearray(image)
        self.sectors = sectors  # index -> (start, end inclusive)
        self.unprotected = False
        self.reset_count = 0
        #: address -> value to force on the next program, to fake a bad write.
        self.corrupt: dict[int, int] = {}
        #: SIZ of every SID 23 read, in order.
        self.seen_steps: list[int] = []
        #: number of leading ``27 01`` requests to refuse with the boot delay.
        self.boot_delay = 0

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
        if sid == 0x27:  # SecurityAccess
            return self._security(payload)
        if sid == 0x36:  # upload TransferData
            return b"\x76"
        if sid == 0x37:  # TransferExit
            return b"\x77"
        if sid == 0xBF:  # RAMjump
            return b"\xff"
        return bytes([0x7F, sid, 0x11])  # serviceNotSupported

    def _security(self, payload: bytes) -> bytes:
        if payload[1] == 0x01:
            if self.boot_delay > 0:
                self.boot_delay -= 1
                return b"\x7f\x27\x37"  # requiredTimeDelayNotExpired
            return b"\x67\x01" + SEED
        if payload[1] == 0x02:
            return b"\x67\x02" if payload[2:] == KEY else b"\x7f\x27\x35"
        return bytes([0x7F, 0x27, 0x12])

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
    """A socketcan-shaped bus running the byte-pipe through a :class:`FakeEcu`."""

    def __init__(self, ecu: FakeEcu) -> None:
        self.ecu = ecu
        self._rx: deque[SimpleNamespace] = deque()
        self._inbuf = bytearray()
        self._need: int | None = None

    def send(self, message: Any) -> None:
        count = message.data[0]
        self._inbuf += bytes(message.data[1 : 1 + count])
        if self._need is None and self._inbuf:
            self._need = (
                (2 + self._inbuf[1] + 1) if self._inbuf[0] == 0 else (1 + self._inbuf[0] + 1)
            )
        if self._need is not None and len(self._inbuf) >= self._need:
            frame = bytes(self._inbuf[: self._need])
            self._inbuf = bytearray()
            self._need = None
            reply = encode_frame(self.ecu.handle(decode_frame(frame)))
            for chunk in _chunks(reply):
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


def _sectors() -> dict[int, tuple[int, int]]:
    rom_map = load_rom_map(PROFILE)
    return {s.index: (s.start, s.end) for s in rom_map.erase_sectors}


def _blank_image() -> bytearray:
    rom_map = load_rom_map(PROFILE)
    return bytearray(b"\xff" * rom_map.image_size)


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
    image = _blank_image()
    image[0x8000:0x8080] = bytes((i * 7) & 0xFF for i in range(0x80))
    link = FakeLink(FakeEcu(bytes(image), _sectors()))
    assert read_region(link, 0x8000, 0x80) == bytes(image[0x8000:0x8080])
    assert all(payload[4] <= 48 for payload in link.log)  # within the single-frame limit


def test_read_pointer_is_big_endian() -> None:
    image = _blank_image()
    image[SELECTOR.offset : SELECTOR.offset + 4] = (0x0000A169).to_bytes(4, "big")
    link = FakeLink(FakeEcu(bytes(image), _sectors()))
    assert read_pointer_be32(link, SELECTOR.offset) == 0x00A169


def test_kernel_present_and_reset() -> None:
    ecu = FakeEcu(bytes(_blank_image()), _sectors())
    link = FakeLink(ecu)
    assert kernel_present(link) is True
    reset_ecu(link)
    assert ecu.reset_count == 1


# --------------------------------------------------------------------------- the plan


def test_resolve_stock_pointer_flashes_the_calibration_sector() -> None:
    rom_map = load_rom_map(PROFILE)
    image = _blank_image()
    image[SELECTOR.offset : SELECTOR.offset + 4] = SELECTOR.stock_pointer.to_bytes(4, "big")
    link = FakeLink(FakeEcu(bytes(image), _sectors()))
    plan = resolve_flash_plan(link, rom_map=rom_map, image=bytes(image))
    assert [s.index for s in plan] == [8]
    assert plan[0].start == 0x08000
    assert plan[0].length == 0x18000


def test_resolve_patched_pointer_flashes_map_slot_then_calibration() -> None:
    rom_map = load_rom_map(PROFILE)
    image = _blank_image()
    image[SELECTOR.offset : SELECTOR.offset + 4] = SELECTOR.patched_pointer.to_bytes(4, "big")
    link = FakeLink(FakeEcu(bytes(image), _sectors()))
    plan = resolve_flash_plan(link, rom_map=rom_map, image=bytes(image))
    assert [s.index for s in plan] == [15, 8]  # map slot first, then checksum sector


def test_resolve_refuses_an_unclassified_selector() -> None:
    rom_map = load_rom_map(PROFILE)
    image = _blank_image()
    image[SELECTOR.offset : SELECTOR.offset + 4] = (0x00DEAD00).to_bytes(4, "big")
    link = FakeLink(FakeEcu(bytes(image), _sectors()))
    with pytest.raises(KernelFlashError, match="unclassified"):
        resolve_flash_plan(link, rom_map=rom_map, image=bytes(image))


def test_resolve_refuses_a_mismatched_image_size() -> None:
    rom_map = load_rom_map(PROFILE)
    link = FakeLink(FakeEcu(bytes(_blank_image()), _sectors()))
    with pytest.raises(KernelFlashError, match="bytes"):
        resolve_flash_plan(link, rom_map=rom_map, image=b"\x00" * 16)


# --------------------------------------------------------------------------- the writer


def _edited_sector(index: int = 8) -> tuple[FakeEcu, FlashSector]:
    start, end = _sectors()[index]
    image = _blank_image()
    image[start : start + 0x400] = bytes((i * 3) & 0xFF for i in range(0x400))
    ecu = FakeEcu(b"\x00" * len(image), _sectors())  # stock memory differs from the edit
    return ecu, FlashSector(index=index, start=start, data=bytes(image[start : end + 1]))


def _writer(link: Any) -> FlashWriter:
    return FlashWriter(link, rom_map=load_rom_map(PROFILE), page_size=NPKERN_PAGE_SIZE)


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
    with pytest.raises(KernelFlashError, match="read back differs"):
        _writer(FakeLink(ecu)).write_sector(sector)
    assert ecu.reset_count == 0


def test_a_partial_sector_is_refused_before_anything_is_erased() -> None:
    # Erase is per whole block: 1 KiB of data for block 8 would erase 96 KiB and
    # program 1 KiB. Refused before the first request, so the flash is untouched.
    ecu = FakeEcu(b"\x00" * len(_blank_image()), _sectors())
    link = FakeLink(ecu)
    sector = FlashSector(index=8, start=0x8000, data=b"\x11" * 0x400)
    with pytest.raises(KernelFlashError, match="whole erase block"):
        _writer(link).write_sector(sector)
    assert link.log == []
    assert bytes(ecu.mem[0x8000:0x20000]) == b"\x00" * 0x18000


def test_a_sector_at_the_wrong_start_is_refused() -> None:
    ecu = FakeEcu(b"\x00" * len(_blank_image()), _sectors())
    link = FakeLink(ecu)
    sector = FlashSector(index=8, start=0x8080, data=b"\x11" * 0x18000)
    with pytest.raises(KernelFlashError, match="whole erase block"):
        _writer(link).write_sector(sector)
    assert link.log == []


def test_an_unknown_erase_block_is_refused() -> None:
    link = FakeLink(FakeEcu(bytes(_blank_image()), _sectors()))
    with pytest.raises(KernelFlashError, match="not in the rom_map"):
        _writer(link).write_sector(FlashSector(index=99, start=0, data=b""))
    assert link.log == []


@pytest.mark.parametrize("page_size", [64, 256])
def test_a_page_size_the_kernel_cannot_take_is_refused_at_construction(page_size: int) -> None:
    # npkern accepts only 128-byte pages; any other size would be refused page by
    # page *after* the erase, leaving the sector blank.
    link = FakeLink(FakeEcu(bytes(_blank_image()), _sectors()))
    with pytest.raises(KernelFlashError, match="kernel's 128"):
        FlashWriter(link, rom_map=load_rom_map(PROFILE), page_size=page_size)
    assert link.log == []


def test_erase_is_refused_without_unprotect() -> None:
    # The FakeEcu refuses flash sub-commands until unprotect; the writer always
    # sends FLREQ + unprotect first, so a plain erase call (bypassing it) fails.
    ecu, sector = _edited_sector()
    link = FakeLink(ecu)
    assert link.xfer(bytes([0xBC, 0x01, 8]))[:1] == b"\x7f"


def test_verify_region() -> None:
    ecu, sector = _edited_sector()
    _writer(FakeLink(ecu)).write_sector(sector)
    link = FakeLink(ecu)
    assert verify_region(link, sector.start, sector.data) is True
    assert verify_region(link, sector.start, b"\x00" * sector.length) is False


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


def test_sci_link_waits_out_response_pending() -> None:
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

    ecu = PendingOnce(bytes(_blank_image()), _sectors())
    link = SciKernelLink(FakeTransport(ecu), inter_request_s=0.0, sleep=lambda _: None)  # type: ignore[arg-type]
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
        boot_delay_seconds=0.0,
        sleep=lambda _: None,
    )


def test_upload_then_open_the_sci_link() -> None:
    transport = FakeTransport(FakeEcu(bytes(_blank_image()), _sectors()))
    _upload(transport)
    assert transport.bauds == []  # the upload never re-times the line
    link = open_sci_kernel_link(transport, sleep=lambda _: None)  # type: ignore[arg-type]
    assert transport.bauds == [SCI_KERNEL_BAUD]
    assert kernel_present(link) is True


def test_upload_never_talks_to_the_kernel_or_the_flash() -> None:
    # Which bus the running kernel answers on depends on its build, so the
    # upload stops at the RAMjump; and nothing in the entry may touch flash.
    ecu = RecordingEcu(bytes(_blank_image()), _sectors())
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


def test_upload_waits_out_the_boot_delay() -> None:
    ecu = FakeEcu(bytes(_blank_image()), _sectors())
    ecu.boot_delay = 2  # first two 27 01 return 7F 27 37
    _upload(FakeTransport(ecu))


def test_upload_raises_on_a_rejected_key() -> None:
    ecu = RecordingEcu(bytes(_blank_image()), _sectors())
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
    transport = SilentTransport(FakeEcu(bytes(_blank_image()), _sectors()))
    with pytest.raises(KernelFlashError, match="no SCI kernel"):
        open_sci_kernel_link(transport, sleep=lambda _: None)  # type: ignore[arg-type]
    assert transport.bauds == [SCI_KERNEL_BAUD, 10400]
    assert transport.baud == 10400


def test_open_the_can_link() -> None:
    link = open_can_kernel_link(
        FakeBus(FakeEcu(bytes(_blank_image()), _sectors())),  # type: ignore[arg-type]
        sleep=lambda _: None,
    )
    assert isinstance(link, CanKernelLink)
    assert read_region(link, 0x8000, 4) == b"\xff\xff\xff\xff"


def test_open_can_link_raises_when_no_kernel_answers() -> None:
    class QuietBus:
        def send(self, message: Any) -> None:
            pass

        def recv(self, timeout: float = 0) -> None:
            return None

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
    image = _blank_image()
    image[0x8000:0x8100] = bytes((i * 11) & 0xFF for i in range(0x100))
    ecu = FakeEcu(bytes(image), _sectors())
    link = SciKernelLink(FakeTransport(ecu), inter_request_s=0.0, sleep=lambda _: None)  # type: ignore[arg-type]
    assert read_region(link, 0x8000, 240, step=240) == bytes(image[0x8000:0x80F0])
    assert len(ecu.seen_steps) == 1 and ecu.seen_steps[0] == 240


def test_read_region_defaults_to_each_links_own_measured_step() -> None:
    # SCI is measured clean at 240, the CAN byte-pipe only at 48: a 240-byte
    # reply is 35 back-to-back frames out of the kernel's single mailbox, which
    # was never tested. One bus's number must not become the other's.
    assert SciKernelLink.max_read_step == SCI_MAX_READ_STEP == 240
    assert CanKernelLink.max_read_step == 48
    ecu = FakeEcu(bytes(_blank_image()), _sectors())
    sci = SciKernelLink(FakeTransport(ecu), inter_request_s=0.0, sleep=lambda _: None)  # type: ignore[arg-type]
    read_region(sci, 0x8000, 300)
    assert ecu.seen_steps == [240, 60]

    can_ecu = FakeEcu(bytes(_blank_image()), _sectors())
    can = CanKernelLink(FakeBus(can_ecu), sleep=lambda _: None)  # type: ignore[arg-type]
    read_region(can, 0x8000, 100)
    assert can_ecu.seen_steps == [48, 48, 4]


@pytest.mark.parametrize("step", [0, 252, 1000])
def test_read_region_refuses_a_step_npkern_cannot_serve(step: int) -> None:
    link = FakeLink(FakeEcu(bytes(_blank_image()), _sectors()))
    with pytest.raises(KernelFlashError, match="npkern's 1..251"):
        read_region(link, 0x8000, 64, step=step)
    assert link.log == []


def test_the_kernel_link_does_not_inherit_the_stock_apps_gap() -> None:
    # The regression this encodes: SciKernelLink used to sleep the vehicle
    # profile's p3_min_ms (55 ms) before every request, including to the kernel,
    # which does not need it -- 83% of a 135 s read-back was that sleep.
    assert KERNEL_INTER_REQUEST_S == 0.001
    ecu = FakeEcu(bytes(_blank_image()), _sectors())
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


def test_the_entry_does_pay_the_stock_applications_gap() -> None:
    # The other side of the split: the stock application really does need it.
    ecu = FakeEcu(bytes(_blank_image()), _sectors())
    napped: list[float] = []
    upload_kernel(
        FakeTransport(ecu),  # type: ignore[arg-type]
        kernel_bytes=b"\x00" * 32,
        encrypt_kernel=lambda b: (b, 0),
        sign_seed=lambda seed: KEY,
        boot_delay_seconds=0.0,
        sleep=napped.append,
    )
    assert napped.count(0.055) >= 5  # one per entry request


def test_a_kernel_link_cannot_be_built_without_saying_which_side_it_talks_to() -> None:
    with pytest.raises(TypeError, match="inter_request_s"):
        SciKernelLink(FakeTransport(FakeEcu(bytes(_blank_image()), _sectors())))  # type: ignore[call-arg,arg-type]


def test_a_rom_map_without_a_selector_cannot_be_flashed() -> None:
    # The selector is geometry and comes from vehicle data. A map that does not
    # state it cannot say which calibration the ECM reads, so it is refused
    # rather than flashed against an address typed into a tool.
    rom_map = load_rom_map(PROFILE).model_copy(update={"map_selector": None})
    link = FakeLink(FakeEcu(bytes(_blank_image()), _sectors()))
    with pytest.raises(KernelFlashError, match="no map_selector"):
        resolve_flash_plan(link, rom_map=rom_map, image=bytes(_blank_image()))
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
