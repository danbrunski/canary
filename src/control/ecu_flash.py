"""The authorized ECU flash transport (W10 step B).

This is the bus-facing half of the reflash path. :mod:`src.control.nonvolatile_write`
owns the operator permission and the live-state interlocks and exposes the
:class:`~src.control.nonvolatile_write.AuthorizedBlockWriter` seam; this module
is the writer that plugs into it, plus the kernel conversation it drives.

**What stays out of here.** The stock ECM exposes no standard-UDS programming
path for the calibration blocks, so a small RAM kernel (npkern, GPLv3) is
uploaded over the K-line entry and run from RAM to erase/program. That binary,
the SecurityAccess seed->key algorithm, and the kernel-upload encryption are all
**injected** -- :func:`upload_kernel` takes them as callables/bytes. Nothing
GPL-licensed or secret is committed here; the kernel travels out-of-band and its
sha256 is pinned in daemon config and checked by the caller (step C). What *is*
here is CANary's own clean-room host logic: framing, the flash command sequence,
read-back verify, and the live target resolution.

The flow, once a kernel link is in hand (:class:`SciKernelLink` over K-line or
:class:`CanKernelLink` over can0):

1. :func:`resolve_flash_plan` reads the ECM's map-selector pointer and returns
   the exact erase sectors to program for ``active_calibration`` -- the block-8
   calibration copy on a stock ROM, the map-slot sector(s) on a patched one.
2. :class:`FlashCompare` compares the module's flash with bytes in hand, using
   the kernel's own CRC command: the whole 1 MiB in 1.2 s, where reading it back
   takes 42 s over CAN and 188 s over K-line.
3. :class:`FlashWriter` (the ``AuthorizedBlockWriter``) erases and programs one
   sector per call and compares it straight after, so a write that did not land
   never advances. The caller (step C) compares again once every sector is
   written, and decides reset policy.

No bus, serial, GPIO or ``can`` import happens at module load: the hardware is
reached only through an injected :class:`KlineTransport` or ``can`` bus, so the
module imports and unit-tests without any of it.
"""

from __future__ import annotations

import errno
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from src.analysis.rom_map import EraseSector, MapSelectorSpec, RomMap
from src.collection.kline import protocol as kp

if TYPE_CHECKING:  # hardware-only; never needed to import or unit-test this module
    import can

    from src.collection.kline.transport import KlineTransport


class KernelFlashError(RuntimeError):
    """The RAM kernel refused a step, or the flash did not match the image."""


# --------------------------------------------------------------------------- framing

#: npkern replies ``7F <sid> 78`` (responsePending, ISO P2*) while it works; the
#: request stays open until a real reply or this timeout.
RESPONSE_PENDING_MAX_S = 6.0
NRC_RESPONSE_PENDING = 0x78
SID_NEGATIVE = 0x7F


def encode_frame(payload: bytes) -> bytes:
    """Wrap ``payload`` in npkern's ISO-14230 framing.

    ``<len> <payload> <cks>`` for 1..63 bytes, ``00 <len> <payload> <cks>`` for
    64..255 (the extended form the kernel needs for a full flash page), where
    ``cks`` is the 8-bit sum of every preceding byte. This is exactly the byte
    stream the kernel sees whether it arrives over K-line or the CAN byte-pipe.
    """
    n = len(payload)
    if n == 0:
        raise KernelFlashError("empty kernel request")
    if n <= 0x3F:
        return kp.encode_length_frame(payload)
    if n > 0xFF:
        raise KernelFlashError(f"kernel request of {n} bytes exceeds 255")
    body = bytes([0x00, n]) + payload
    return body + bytes([sum(body) & 0xFF])


def decode_frame(frame: bytes) -> bytes:
    """The payload carried by a single-length or extended npkern frame.

    Inverse of :func:`encode_frame`; raises on a short frame or a bad checksum.
    """
    if not frame:
        raise KernelFlashError("empty kernel reply")
    if frame[0] == 0x00:
        if len(frame) < 2:
            raise KernelFlashError(f"truncated extended frame: {frame.hex(' ')}")
        length = frame[1]
        head = 2
    else:
        length = frame[0]
        head = 1
    end = head + length
    if len(frame) < end + 1:
        raise KernelFlashError(f"truncated frame ({len(frame)} bytes): {frame.hex(' ')}")
    if (sum(frame[:end]) & 0xFF) != frame[end]:
        raise KernelFlashError(f"bad checksum: {frame.hex(' ')}")
    return frame[head:end]


def cks_add8(data: bytes) -> int:
    """npkern's flash-page check byte: an 8-bit sum with end-around carry."""
    total = 0
    for byte in data:
        total += byte
        if total & 0x100:
            total += 1
        total &= 0xFF
    return total


def _response_pending(reply: bytes) -> bool:
    """``7F <sid> 78``: the kernel is still working and the real reply follows."""
    return reply[:1] == bytes([SID_NEGATIVE]) and reply[2:3] == bytes([NRC_RESPONSE_PENDING])


def _chunks(data: bytes, size: int = 7) -> list[bytes]:
    return [data[i : i + size] for i in range(0, len(data), size)]


# ----------------------------------------------------------------- the kernel link

#: CAN ids the npkern CAN build inherits from the stock OBD mailboxes: host ->
#: kernel on the functional request id, kernel -> host on the first response id.
CAN_REQUEST_ID = 0x7DF
CAN_RESPONSE_ID = 0x7E8


class KernelLink(Protocol):
    """One request/response to the running kernel, transport-neutral.

    The bootstrap (SecurityAccess + kernel upload) is always K-line; a link
    carries the conversation with the *running* kernel, over SCI or CAN. ``xfer``
    returns the decoded payload (service byte first) or ``b""`` if nothing
    usable came back -- callers test the service echo and bail.
    """

    #: ``"kline"`` or ``"can"``; named so audit and errors can say which path.
    kind: str
    #: The largest SID 23 read this transport is *measured* clean at, so
    #: :func:`read_region` cannot carry one bus's proven step onto the other.
    max_read_step: int

    def xfer(self, payload: bytes, timeout: float = 0.8) -> bytes: ...

    def close(self) -> None: ...


#: Gap the *running kernel* needs between requests, measured on the bench
#: (2026-12-28): every step/gap pair down to 0 ms read a known 4 KiB window
#: byte-correct, 63 reads over 300+ requests. 1 ms is 97 % of the achievable
#: rate and leaves margin for host scheduling jitter under daemon load, which
#: 0 ms does not. **Not** the vehicle profile's ``p3_min_ms`` (55 ms): that is
#: the *stock application's* gap, and paying it per request is what made the
#: first read-back run at 0.7 KB/s instead of 5.5 (W10 step B).
KERNEL_INTER_REQUEST_S = 0.001

#: Largest SID 23 step measured clean over SCI. npkern allows siz <= 251 and its
#: reply adds the service byte plus the echoed 3-byte address, so 240 keeps the
#: frame within one length byte.
SCI_MAX_READ_STEP = 240


class SciKernelLink:
    """The running kernel, or the stock application, over K-line/SCI.

    ``inter_request_s`` has no default on purpose. The stock application (the
    entry) and the kernel need different gaps, and silently inheriting the
    vehicle profile's ``p3_min_ms`` cost 8x on every read-back and then 2x on
    every kernel upload. Both callers must say which they are talking to.
    """

    kind = "kline"
    max_read_step = SCI_MAX_READ_STEP

    def __init__(
        self,
        transport: KlineTransport,
        *,
        inter_request_s: float,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._t = transport
        self._gap = inter_request_s
        self._sleep = sleep
        self._clock = clock

    def _read_frame(self, timeout: float) -> bytes:
        """One npkern frame, single-length or extended (``00 <len>``).

        ``KlineTransport.read_frame`` parses only the single-length header, which
        is all the stock ECM ever sends; the kernel also sends the extended form
        for a reply over 63 bytes, and reading it is what lifts a read from 59 to
        240 bytes a request. Mirrors :func:`encode_frame`, which already emits
        both forms.
        """
        first = self._t.read_exact(1, timeout)
        if first == b"\x00":
            head = first + self._t.read_exact(1, timeout)
            length = head[1]
        else:
            head = first
            length = first[0]
        # The payload and its checksum, timed from the wire: 241 bytes at 62500
        # baud is ~39 ms, so a fixed short timeout would fail the long replies.
        return head + self._t.read_exact(length + 1, (length + 1) * self._t.char_s + 0.25)

    def xfer(self, payload: bytes, timeout: float = 0.8) -> bytes:
        if self._gap:
            self._sleep(self._gap)
        self._t.send_frame(encode_frame(payload))
        deadline = self._clock() + RESPONSE_PENDING_MAX_S
        while True:
            reply = decode_frame(self._read_frame(timeout))
            if not _response_pending(reply) or self._clock() > deadline:
                return reply

    def close(self) -> None:
        # The KlineTransport's lifetime belongs to the caller.
        pass


#: Pause after each frame to the kernel, measured on the bench (2026-12-29) with
#: requests the size of a page program (20 frames): 5,000 of 5,000 answered at
#: this gap, 5.7 ms each, against 41 ms at the 2 ms used before. The wire itself
#: takes about 5 ms, so there is nothing left to gain below this.
CAN_INTER_FRAME_S = 0.0002
#: A frame the interface has no queue space for was never sent, so it is sent
#: again. can0 queues 10 frames and a page is 20: with no gap at all, every page
#: filled the queue and python-can raised.
CAN_QUEUE_FULL_WAIT_S = 0.0005
CAN_QUEUE_FULL_TRIES = 400

#: What :meth:`CanKernelLink.resync` sends. ``55`` cannot begin a message (the
#: kernel drops a first byte of ``01xxxxxx``), so whatever is left over once the
#: broken message ends is thrown away.
CAN_RESYNC_BYTE = 0x55
#: More than the longest message can still be waiting for: a 4-byte header, 255
#: bytes of data and the checksum.
CAN_RESYNC_LENGTH = 266
#: How long the kernel is then deaf. It sits out 10 ms after each byte it drops,
#: and up to two frames (14 bytes) are still queued when the last is sent. 80 of
#: 80 broken messages cleared at 0.15 s and 22 of 25 at 0.05 (bench, 2026-12-29).
CAN_RESYNC_SETTLE_S = 0.3


class CanKernelLink:
    """The running kernel over the HCAN byte-pipe on can0.

    Each CAN frame carries ``[count][<=7 bytes]``; this tunnels exactly the
    ISO-14230 byte stream the kernel would see on K-line, so the framing and the
    whole command protocol are identical to the SCI path.
    """

    kind = "can"
    #: 25.1 KB/s, byte-correct over 32 KiB (bench, 2026-12-29); 48 gave 19.3.
    max_read_step = 240

    def __init__(
        self,
        bus: can.BusABC,
        *,
        inter_frame_s: float = CAN_INTER_FRAME_S,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._bus = bus
        self._gap = inter_frame_s
        self._clock = clock
        self._sleep = sleep

    def _send_bytes(self, data: bytes) -> None:
        import can  # local: only the CAN path needs python-can

        for chunk in _chunks(data):
            self._send(
                can.Message(
                    arbitration_id=CAN_REQUEST_ID,
                    data=bytes([len(chunk)]) + chunk,
                    is_extended_id=False,
                )
            )
            self._sleep(self._gap)

    def resync(self) -> None:
        """End a message the kernel is still waiting for the rest of.

        The kernel has no timeout: half a message, from a program that died while
        sending it or from anything else that transmits on its id, leaves it
        waiting for the rest and answering nothing. Filler runs that message out,
        its checksum does not match, and the kernel drops it.

        One in 256 will match. What then runs is the command that was cut off,
        with filler for its missing bytes. An erase fits in one frame, so it is
        never cut; a page program can be, and it lands in the page it was already
        aimed at, in a sector that is on record as unverified.
        """
        self._send_bytes(bytes([CAN_RESYNC_BYTE]) * CAN_RESYNC_LENGTH)
        self._sleep(CAN_RESYNC_SETTLE_S)

    def _send(self, message: can.Message) -> None:
        """Queue one frame, waiting while the interface's queue is full."""
        for _ in range(CAN_QUEUE_FULL_TRIES):
            try:
                self._bus.send(message)
                return
            except Exception as exc:
                # python-can's CanOperationError carries the errno; its class is
                # not imported here, and every other failure is the caller's.
                if getattr(exc, "error_code", None) != errno.ENOBUFS:
                    raise
            self._sleep(CAN_QUEUE_FULL_WAIT_S)
        raise KernelFlashError(
            "the CAN interface's send queue stayed full: nothing on the bus is taking frames"
        )

    def xfer(self, payload: bytes, timeout: float = 0.8) -> bytes:
        while self._bus.recv(timeout=0):  # drop stale frames
            pass
        self._send_bytes(encode_frame(payload))
        buf = bytearray()
        need: int | None = None
        pending_until = self._clock() + RESPONSE_PENDING_MAX_S
        deadline = self._clock() + timeout
        while self._clock() < deadline:
            message = self._bus.recv(timeout=timeout)
            if message is None or message.arbitration_id != CAN_RESPONSE_ID:
                continue
            count = message.data[0]
            buf += bytes(message.data[1 : 1 + count])
            if need is None and buf:
                need = (2 + buf[1] + 1) if buf[0] == 0x00 else (1 + buf[0] + 1)
            if need is not None and len(buf) >= need:
                reply = decode_frame(bytes(buf[:need]))
                if not _response_pending(reply) or self._clock() > pending_until:
                    return reply
                # Still working: as on K-line, the request stays open. Each
                # reply starts its own CAN frame, so nothing is left in ``buf``.
                buf.clear()
                need = None
                deadline = self._clock() + timeout
        return b""

    def close(self) -> None:
        shutdown = getattr(self._bus, "shutdown", None)
        if shutdown is not None:
            shutdown()


# --------------------------------------------------------------------- kernel ops

#: npkern's own cap on one SID 23 read (``siz <= 251``). The per-transport
#: ceiling is the link's ``max_read_step``, each left where it was measured.
NPKERN_MAX_READ_STEP = 251
SID_READ = 0x23
SID_RESET = 0x11
SID_START = 0x81
SID_FLASH_REQUEST = 0x34
SID_FLASH = 0xBC
FLASH_UNPROTECT = (0x55, 0xAA)
FLASH_ERASE = 0x01
FLASH_WRITE = 0x02
#: The only page size npkern's program command accepts (``SIDFL_WB_DLEN``,
#: fixed in the kernel). Any other size would be refused page by page *after*
#: the erase, leaving the sector blank, so :class:`FlashWriter` refuses it first.
NPKERN_PAGE_SIZE = 128


#: What a link raises when the ECM does not (usefully) answer: our own
#: :class:`KernelFlashError`, K-line's ``KlineTimeoutError`` / ``KlineTransportError``
#: (``RuntimeError`` subclasses; the SCI path raises one when the line stays
#: silent, which is exactly what follows a reset) and ``KlineProtocolError``
#: (``ValueError``). Named by base class so the transport need not be imported.
_NO_ANSWER: tuple[type[Exception], ...] = (RuntimeError, ValueError)


def kernel_present(link: KernelLink, *, timeout: float = 0.8) -> bool:
    """Whether the kernel answers StartCommunication (``81`` -> ``C1``)."""
    try:
        return link.xfer(bytes([SID_START]), timeout)[:1] == b"\xc1"
    except _NO_ANSWER:
        return False


def read_region(link: KernelLink, start: int, length: int, *, step: int | None = None) -> bytes:
    """Read ``length`` bytes from ``start`` with SID 23.

    ``step`` defaults to the link's own measured ``max_read_step`` rather than a
    shared constant: SCI and the CAN byte-pipe were proven at different sizes,
    and one bus's number must not silently become the other's.
    """
    step = link.max_read_step if step is None else step
    if not 1 <= step <= NPKERN_MAX_READ_STEP:
        raise KernelFlashError(
            f"read step {step} is outside npkern's 1..{NPKERN_MAX_READ_STEP} bytes a request"
        )
    out = bytearray()
    offset = 0
    while offset < length:
        want = min(step, length - offset)
        addr = start + offset
        reply = link.xfer(
            bytes([SID_READ, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF, want])
        )
        if reply[:1] != b"\x63" or len(reply) < 1 + want:
            raise KernelFlashError(f"SID 23 read @0x{addr:06X} failed: {reply[:8].hex(' ')}")
        out += reply[1 : 1 + want]
        offset += want
    return bytes(out)


def read_pointer_be32(link: KernelLink, offset: int) -> int:
    """Read a big-endian 32-bit pointer stored at ``offset`` (SH-2 is BE)."""
    return int.from_bytes(read_region(link, offset, 4), "big")


def reset_ecu(link: KernelLink) -> None:
    """Send SID 11 (restart). The ECM stops answering, so no reply is required.

    Never call this with a sector erased or half-written: a reset then boots an
    empty calibration, and the bench unit has no boot-mode recovery. The caller
    enforces that (write + verify every planned sector first)."""
    try:
        link.xfer(bytes([SID_RESET]), 0.6)
    except _NO_ANSWER:
        pass  # a missing reply is the expected case: the ECM is resetting


# ------------------------------------------------------------- the flash compare

SID_CONFIG = 0xBE
CONFIG_CRC_COMPARE = 0x03
NRC_CRC_MISMATCH = 0x77
#: npkern's CRC compare covers four 256-byte chunks a request, numbered from
#: address 0 in 256-byte units.
CRC_CHUNK = 256
CRC_SPAN = 4 * CRC_CHUNK


def _crc16_table() -> tuple[int, ...]:
    table = []
    for value in range(256):
        for _ in range(8):
            value = (value >> 1) ^ 0xBAAD if value & 1 else value >> 1
        table.append(value)
    return tuple(table)


_CRC16_TABLE = _crc16_table()


def crc16(data: bytes) -> int:
    """npkern's CRC16 (reflected, polynomial 0xBAAD, initial value 0).

    Koopman's choice for blocks of up to 2,048 bits, which is one chunk: it
    detects every change of up to three bits, and every burst of up to 16.
    """
    crc = 0
    for byte in data:
        crc = (crc >> 8) ^ _CRC16_TABLE[(crc ^ byte) & 0xFF]
    return crc


class FlashCompare:
    """Compares the module's flash with bytes in hand, inside the kernel.

    The kernel computes the CRCs from flash, so nothing is read over the bus:
    1.2 s for the whole 1 MiB over CAN (bench, 2026-12-29).

    Built by proving itself: it reads 1 KiB the ordinary way, and the compare
    must accept the CRCs of those bytes and reject them with any chunk altered.
    A compare that always agreed would otherwise plan nothing and verify
    everything, so one that has not been shown to refuse cannot be had.
    """

    def __init__(self, link: KernelLink, *, prove_at: int) -> None:
        self._link = link
        start = prove_at - prove_at % CRC_SPAN
        known = read_region(link, start, CRC_SPAN)
        if not self._span_matches(start, known):
            raise KernelFlashError(
                f"the kernel's CRC compare rejects the bytes it just read at 0x{start:06X}, so it "
                "cannot say what the flash holds"
            )
        for chunk in range(0, CRC_SPAN, CRC_CHUNK):
            altered = bytearray(known)
            altered[chunk] ^= 0x01
            if self._span_matches(start, bytes(altered)):
                raise KernelFlashError(
                    f"the kernel's CRC compare accepts altered bytes at 0x{start + chunk:06X}, so "
                    "its agreement means nothing"
                )

    def _span_matches(self, start: int, expected: bytes) -> bool:
        body = bytes([SID_CONFIG, CONFIG_CRC_COMPARE]) + (start // CRC_CHUNK).to_bytes(2, "big")
        for offset in range(0, CRC_SPAN, CRC_CHUNK):
            body += crc16(expected[offset : offset + CRC_CHUNK]).to_bytes(2, "big")
        reply = self._link.xfer(body)
        if reply[:1] == bytes([SID_CONFIG + 0x40]):
            return True
        if reply[:3] == bytes([SID_NEGATIVE, SID_CONFIG, NRC_CRC_MISMATCH]):
            return False
        raise KernelFlashError(
            f"CRC compare @0x{start:06X} failed: {reply[:8].hex(' ') or 'no answer'}"
        )

    def first_difference(self, start: int, expected: bytes) -> int | None:
        """Where the first 1 KiB that differs begins, or ``None`` when none does."""
        if start % CRC_CHUNK or len(expected) % CRC_SPAN:
            raise KernelFlashError(
                f"0x{start:06X}+{len(expected):#x} is not whole {CRC_SPAN}-byte spans"
            )
        for offset in range(0, len(expected), CRC_SPAN):
            if not self._span_matches(start + offset, expected[offset : offset + CRC_SPAN]):
                return start + offset
        return None

    def holds(self, start: int, expected: bytes) -> bool:
        """Whether the flash at ``start`` holds ``expected``.

        A range the CRC command cannot address is read and compared instead.
        """
        if start % CRC_CHUNK or len(expected) % CRC_SPAN:
            return read_region(self._link, start, len(expected)) == expected
        return self.first_difference(start, expected) is None


# ------------------------------------------------------------------- the flash plan


@dataclass(frozen=True)
class FlashDifference:
    """Where the module's flash is not the image."""

    #: Erase sectors holding at least one different byte.
    sectors: frozenset[int]
    #: Inclusive spans outside every erase sector that differ, which no write
    #: could reach.
    uncovered: tuple[tuple[int, int], ...] = ()

    @property
    def equal(self) -> bool:
        return not self.sectors and not self.uncovered


def flash_difference(
    *,
    rom_map: RomMap,
    image: bytes,
    holds: Callable[[int, bytes], bool],
    only: Collection[int] | None = None,
) -> FlashDifference:
    """Compare the module's flash with ``image``, every byte the map describes.

    ``holds`` answers whether the flash at an address holds these bytes
    (:meth:`FlashCompare.holds`). ``only`` limits the comparison to those erase
    sectors, for a write that owned no others.
    """
    if len(image) != rom_map.image_size:
        raise KernelFlashError(
            f"image is {len(image):,} bytes; rom_map says {rom_map.image_size:,}"
        )
    return FlashDifference(
        sectors=frozenset(
            sector.index
            for sector in rom_map.erase_sectors
            if (only is None or sector.index in only)
            and not holds(sector.start, image[sector.start : sector.end + 1])
        ),
        uncovered=tuple(
            (start, end)
            for start, end in (_uncovered_spans(rom_map) if only is None else ())
            if not holds(start, image[start : end + 1])
        ),
    )


@dataclass(frozen=True)
class FlashSector:
    """One erase block to program, with the exact bytes it must end up holding.

    ``index`` is the SH7058 erase-block number (npkern ``BC 01 <index>``), equal
    to the ``rom_map`` erase-sector index. ``data`` is that sector's span of the
    full image.
    """

    index: int
    start: int
    data: bytes

    @property
    def length(self) -> int:
        return len(self.data)


def _sector_containing(rom_map: RomMap, address: int) -> EraseSector:
    for sector in rom_map.erase_sectors:
        if sector.start <= address <= sector.end:
            return sector
    raise KernelFlashError(f"no erase sector contains 0x{address:06X}")


def _sector_work(rom_map: RomMap, sector: EraseSector, image: bytes) -> FlashSector:
    end = sector.end + 1  # erase-sector spans are inclusive
    return FlashSector(index=sector.index, start=sector.start, data=image[sector.start : end])


def _uncovered_spans(rom_map: RomMap) -> list[tuple[int, int]]:
    """Inclusive spans of the image no declared erase sector covers.

    Geometry, computed from the sectors rather than scanned byte by byte: a
    rom_map whose sectors tile the whole image returns ``[]`` and costs
    nothing. The 2008's do tile it; a map that does not is a map through which
    part of an image can never be written.
    """
    gaps: list[tuple[int, int]] = []
    cursor = 0
    for sector in sorted(rom_map.erase_sectors, key=lambda s: s.start):
        if sector.start > cursor:
            gaps.append((cursor, sector.start - 1))
        cursor = max(cursor, sector.end + 1)
    if cursor < rom_map.image_size:
        gaps.append((cursor, rom_map.image_size - 1))
    return gaps


def plan_image_equality(
    *,
    rom_map: RomMap,
    image: bytes,
    difference: FlashDifference,
    protected: Collection[int],
    only: Collection[int] | None = None,
) -> list[FlashSector]:
    """The erase sectors to program so the ECU's flash equals ``image``.

    This is the plan for an operation :func:`resolve_flash_plan` cannot
    express: changing which *program* the ECM runs. Loading an UpRev tune onto
    the stock bench ECM, reverting it to its own stock image, and putting a
    format of our own on the truck and reverting it to UpRev are all the same
    operation -- make this flash equal this image -- and differ only in which
    image is which.

    ``difference`` is this module's live flash compared with ``image``
    (:func:`flash_difference`), boot sectors included. Nothing is planned from
    an assumption about what the module holds, a stored backup's included.

    Only sectors whose bytes differ are programmed. On the bench ECM measured
    2026-12-29 that is 6 of 16 sectors for a stock -> UpRev conversion (8, 9,
    10, 11, 14, 15): the other ten, boot included, are byte-identical and are
    not erased, so they cost no wear and cannot be damaged.

    Refusals, all before any erase:

    - a sector in ``protected`` whose bytes differ. The recipe names those
      (boot, on the N50); a conversion that needs one is not a conversion this
      tool performs, whatever else is true.
    - bytes that differ outside every declared erase sector. The write would
      report success and leave the flash *not* equal to the image, which is
      the one thing this function promises.
    - nothing differs at all: the module already holds this image, so no ECU
      session is spent to find that out again.

    ``only`` limits the plan to those erase sectors, for finishing a write that
    owned no others. The promise is then about them alone, so a difference
    elsewhere is neither written nor a refusal.

    Ordering: ascending address, except the sector holding the checksum words
    goes last. A conversion interrupted part-way then leaves an image whose
    checksum does not match its contents, rather than one that claims to be
    valid and is not.
    """
    if len(image) != rom_map.image_size:
        raise KernelFlashError(
            f"image is {len(image):,} bytes; rom_map says {rom_map.image_size:,}"
        )

    differing = [
        sector
        for sector in rom_map.erase_sectors
        if sector.index in difference.sectors and (only is None or sector.index in only)
    ]

    blocked = sorted(sector.index for sector in differing if sector.index in protected)
    if blocked:
        raise KernelFlashError(
            f"this image differs from the ECU inside protected erase "
            f"{'sector' if len(blocked) == 1 else 'sectors'} {', '.join(map(str, blocked))}, "
            "which this vehicle's rom_flash.yaml forbids erasing. Those sectors hold the code "
            "that accepts a kernel upload: erasing one puts the only way back out of reach, so "
            "a failed write there is not recoverable by anything this tool can do. Refusing "
            "before any erase."
        )

    for gap_start, gap_end in difference.uncovered if only is None else ():
        raise KernelFlashError(
            f"the image differs from the ECU inside 0x{gap_start:06X}-0x{gap_end:06X}, which "
            "lies outside every erase sector this rom_map declares, so no write could ever "
            "reach it. The flash would report success and still not equal the image; this "
            "rom_map's erase_sectors do not cover its image_size."
        )

    if not differing:
        raise KernelFlashError(
            "the ECU's flash already equals this image; there is nothing to write"
        )

    checksum_sector = _sector_containing(rom_map, rom_map.checksums.sum_offset).index
    ordered = sorted(differing, key=lambda s: (s.index == checksum_sector, s.start))
    return [_sector_work(rom_map, sector, image) for sector in ordered]


def _check_image_layout(
    rom_map: RomMap, selector: MapSelectorSpec, image: bytes, pointer: int
) -> None:
    """Refuse an image built for a different calibration layout than the ECM has.

    The selector word lives in the *program* area, in neither erase sector a
    calibration flash writes, so a flash never moves it: the ECM keeps reading
    whichever copy it read before. That makes the same word inside the image a
    statement of which layout the image was built for, and the two must agree.

    The failure this stops is quiet and bad. Flashing a stock-layout image onto
    a patched ECM writes the map-slot sector from the image's bytes at the slot
    base -- which in a stock-layout ROM were never populated, so the ECM would
    come up reading erased flash as its fuel map. The other direction is merely
    useless (the tune sits in a slot the ECM does not read), but it is the same
    mistake and gets the same refusal.

    Both pointers are checked against ``image``'s own word rather than inferred
    from where its tune happens to be, because "which calibration does this ECM
    read" and "where did the tuner put the tables" are two questions.
    """
    end = selector.offset + 4
    if end > len(image):
        return  # the size check above already rejected a short image
    in_image = int.from_bytes(image[selector.offset : end], "big")
    if in_image == pointer:
        return
    names = {selector.stock_pointer: "stock", selector.patched_pointer: "patched"}
    raise KernelFlashError(
        f"this image was built for a {names.get(in_image, 'unrecognised')} ECM "
        f"(selector 0x{in_image:08X}) but the one on the bus reads "
        f"{names.get(pointer, 'unrecognised')} (0x{pointer:08X}). A calibration flash does not "
        "write the selector, so the ECM would keep reading the copy it reads now: flashing this "
        "image would leave it reading a calibration this image never wrote. Build the image for "
        "the ECM in front of you, or change which copy the ECM reads first."
    )


def resolve_flash_plan(
    link: KernelLink,
    *,
    rom_map: RomMap,
    image: bytes,
) -> list[FlashSector]:
    """The erase sectors to program for ``active_calibration``, read live.

    Reads the map selector the ``rom_map`` declares and classifies the ROM. A
    stock ROM flashes only the calibration sector (the one holding the checksum
    words). A patched ROM flashes the map-slot sector and then the calibration
    sector (the checksum words move with it). A pointer that is neither known
    value is refused rather than guessed -- an unclassified ECU state never gets
    a write.

    The selector comes from the vehicle's ``rom_map``, never from the caller: a
    map that does not declare one cannot be flashed, instead of being flashed
    against an address somebody typed into a tool.
    """
    if len(image) != rom_map.image_size:
        raise KernelFlashError(f"image is {len(image)} bytes; rom_map says {rom_map.image_size}")
    selector = rom_map.map_selector
    if selector is None:
        raise KernelFlashError(
            "the rom_map declares no map_selector, so which calibration the ECM reads is "
            "unknown; refusing to flash"
        )
    pointer = read_pointer_be32(link, selector.offset)
    _check_image_layout(rom_map, selector, image, pointer)
    calibration = _sector_containing(rom_map, rom_map.checksums.sum_offset)
    if pointer == selector.stock_pointer:
        sectors = [calibration]
    elif pointer == selector.patched_pointer:
        if rom_map.map_slots is None:
            raise KernelFlashError(
                "map-selector reads patched but the rom_map declares no map_slots"
            )
        map_sector = _sector_containing(rom_map, rom_map.map_slots.base)
        sectors = [map_sector, calibration]
    else:
        raise KernelFlashError(
            f"map-selector @0x{selector.offset:06X} = 0x{pointer:08X} is neither the stock "
            f"(0x{selector.stock_pointer:08X}) nor patched (0x{selector.patched_pointer:08X}) "
            "pointer; refusing to flash an unclassified ECU state"
        )
    work = [_sector_work(rom_map, sector, image) for sector in sectors]
    for piece in work:
        if piece.data.count(0xFF) == len(piece.data):
            raise KernelFlashError(
                f"the image's bytes for erase block {piece.index} (0x{piece.start:06X} "
                f"+0x{piece.length:X}) are entirely erased. Programming them would leave the ECM "
                "reading blank flash where this block's tables belong. An independent check on "
                "the layout agreeing, because an image can carry the right selector and still "
                "have never had that block populated."
            )
    return work


# ----------------------------------------------------------------------- the writer


class FlashWriter:
    """Erase + program + compare one sector per call.

    Satisfies :class:`~src.control.nonvolatile_write.AuthorizedBlockWriter`
    (``__call__(authorization, index, block)``), so step C hands it to
    ``execute_authorized_blocks`` and the gate re-checks the engine-off /
    stationary interlocks between sectors. A sector that does not match the image
    raises before any further sector or reset -- a failed write leaves the kernel
    live and re-flashable, never a reset onto bad bytes.

    Two checks, both of flash itself: the kernel compares every page it programs
    with the bytes it was sent, and ``compare`` then covers the whole sector,
    including the pages left as the erase made them.
    """

    def __init__(
        self,
        link: KernelLink,
        *,
        rom_map: RomMap,
        page_size: int,
        compare: FlashCompare,
        erase_timeout_s: float = 6.0,
        page_timeout_s: float = 3.0,
    ) -> None:
        if page_size != NPKERN_PAGE_SIZE:
            raise KernelFlashError(
                f"page_size {page_size} is not the kernel's {NPKERN_PAGE_SIZE}: every page "
                "would be refused after the erase, leaving the sector blank"
            )
        self._link = link
        self._compare = compare
        #: Erase-block index -> (start, end inclusive), from the rom_map.
        self._spans = {s.index: (s.start, s.end) for s in rom_map.erase_sectors}
        self._page_size = page_size
        self._erase_timeout = erase_timeout_s
        self._page_timeout = page_timeout_s

    def write_sector(self, sector: FlashSector) -> None:
        self._check_span(sector)  # before any bus traffic: nothing is erased on a refusal
        self._enable_flash(sector)
        self._erase(sector)
        self._program(sector)
        self._verify(sector)

    # AuthorizedBlockWriter: the gate has already re-checked the interlocks.
    def __call__(self, authorization: object, position: int, block: FlashSector) -> None:
        """Satisfy ``AuthorizedBlockWriter``.

        ``position`` is the block's place in the plan (0, 1, ...), which is
        **not** its erase-sector number -- ``block.index`` is. Two integers that
        look alike, so this takes the sector from the block and never from the
        argument, and the argument is named for what it is.
        """
        self.write_sector(block)

    def _check_span(self, sector: FlashSector) -> None:
        """Refuse a sector that is not exactly one whole erase block.

        Erase is per block: a sector carrying less than its block's full span
        would erase all of it and program only part, leaving the rest blank.
        """
        span = self._spans.get(sector.index)
        if span is None:
            raise KernelFlashError(f"erase block {sector.index} is not in the rom_map")
        start, end = span
        if sector.start != start or sector.length != end + 1 - start:
            raise KernelFlashError(
                f"sector {sector.index} carries 0x{sector.start:06X}+{sector.length:#x}, not its "
                f"whole erase block 0x{start:06X}-0x{end:06X}: the erase would blank the rest"
            )
        if sector.length % self._page_size:
            raise KernelFlashError(
                f"erase block {sector.index} ({sector.length} bytes) is not a whole number of "
                f"{self._page_size}-byte pages"
            )

    def _enable_flash(self, sector: FlashSector) -> None:
        if self._link.xfer(bytes([SID_FLASH_REQUEST]))[:1] != b"\x74":
            raise KernelFlashError(f"FLREQ (34) refused before sector {sector.index}")
        if self._link.xfer(bytes([SID_FLASH, *FLASH_UNPROTECT]))[:1] != b"\xfc":
            raise KernelFlashError(f"unprotect (BC 55 AA) refused before sector {sector.index}")

    def _erase(self, sector: FlashSector) -> None:
        reply = self._link.xfer(bytes([SID_FLASH, FLASH_ERASE, sector.index]), self._erase_timeout)
        if reply[:1] != b"\xfc":
            raise KernelFlashError(f"erase of sector {sector.index} refused: {reply[:4].hex(' ')}")

    def _program(self, sector: FlashSector) -> None:
        """Program every page that is not blank: the erase already made those.

        A quarter of a stock <-> UpRev conversion, and 13 of 14 pages of the
        map-slot sector.
        """
        blank = b"\xff" * self._page_size
        for offset in range(0, sector.length, self._page_size):
            addr = sector.start + offset
            page = sector.data[offset : offset + self._page_size]
            if page == blank:
                continue
            body = (
                bytes(
                    [SID_FLASH, FLASH_WRITE, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF]
                )
                + page
            )
            body += bytes([cks_add8(body[2:])])  # check byte over address + data
            reply = self._link.xfer(body, self._page_timeout)
            if reply[:1] != b"\xfc":
                raise KernelFlashError(
                    f"program page @0x{addr:06X} failed ({reply[:4].hex(' ')}); not resetting"
                )

    def _verify(self, sector: FlashSector) -> None:
        span = self._compare.first_difference(sector.start, sector.data)
        if span is None:
            return
        where = f"in the 1 KiB at 0x{span:06X}"
        back = read_region(self._link, span, CRC_SPAN)
        want = sector.data[span - sector.start : span - sector.start + CRC_SPAN]
        for offset, (got, meant) in enumerate(zip(back, want, strict=True)):
            if got != meant:
                where = f"at 0x{span + offset:06X} ({got:02X} != {meant:02X})"
                break
        raise KernelFlashError(
            f"sector {sector.index} differs from the image {where}; not resetting"
        )


# --------------------------------------------------------------- the K-line entry

#: npkern upload block size for the stock app's TransferData (36) step.
UPLOAD_BLOCK = 32


def upload_kernel(
    transport: KlineTransport,
    *,
    kernel_bytes: bytes,
    encrypt_kernel: Callable[[bytes], tuple[bytes, int]],
    sign_seed: Callable[[bytes], bytes],
    security_levels: Sequence[int],
    boot_delay_seconds: float,
    inter_request_s: float,
    start_comm_attempts: int = 6,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """SecurityAccess + upload the RAM kernel over K-line, and start it.

    The entry is always K-line. ``sign_seed`` (the external, out-of-Git seed->key
    for this ECU) and ``encrypt_kernel`` (the kernel-upload transform) are
    injected, so no secret or GPL-derived code lives here; ``kernel_bytes`` is
    the out-of-band kernel the caller has sha-checked against daemon config.

    Returns once the ECM has jumped into the kernel; it does **not** talk to the
    kernel, because which bus the kernel answers on depends on its build (the
    SCI build on K-line, the CAN build only on can0) and the bytes cannot say
    which. Open the matching link next: :func:`open_sci_kernel_link` or
    :func:`open_can_kernel_link`, chosen from the recipe's transport.

    ``security_levels`` is the recipe's ``entry.security_levels``: which one is
    served belongs to the program the ECM runs, so each is asked until one is.

    ``inter_request_s`` is the recipe's ``entry.inter_request_ms``: what this
    ECM's own program needs between requests while it takes the kernel, which is
    most of the entry's time and far less than the profile's ``p3_min_ms``.

    Raises :class:`KernelFlashError` at the first step the ECM refuses; it never
    erases or programs anything -- that is :class:`FlashWriter`.
    """
    entry = SciKernelLink(transport, inter_request_s=inter_request_s, sleep=sleep)
    level, seed = _request_seed(
        transport, entry, security_levels, boot_delay_seconds, start_comm_attempts, sleep
    )
    if entry.xfer(bytes([0x27, level + 1]) + sign_seed(seed))[:1] != b"\x67":
        raise KernelFlashError("SecurityAccess key rejected")

    encrypted, checksum = encrypt_kernel(kernel_bytes)
    if entry.xfer(bytes([0x34, 0x80]))[:1] != b"\x74":
        raise KernelFlashError("kernel RequestDownload (34 80) refused")
    for block in range(len(encrypted) // UPLOAD_BLOCK):
        chunk = encrypted[block * UPLOAD_BLOCK : (block + 1) * UPLOAD_BLOCK]
        body = bytes([0x36, block >> 8, block & 0xFF, 0x20]) + chunk
        if entry.xfer(body)[:1] != b"\x76":
            raise KernelFlashError(f"kernel upload block {block} refused")
    if entry.xfer(bytes([0x37, checksum >> 8, checksum & 0xFF]))[:1] != b"\x77":
        raise KernelFlashError("kernel TransferExit (37) refused")
    if (
        entry.xfer(bytes([0xBF, 0x00]))[:1] != b"\xff"
        or entry.xfer(bytes([0xBF, 0x01]))[:1] != b"\xff"
    ):
        raise KernelFlashError("kernel RAMjump (BF) refused")


#: npkern's SCI build answers at this speed once running.
SCI_KERNEL_BAUD = 62500


def open_sci_kernel_link(
    transport: KlineTransport,
    *,
    kernel_baud: int = SCI_KERNEL_BAUD,
    inter_request_s: float = KERNEL_INTER_REQUEST_S,
    settle_s: float = 0.15,
    sleep: Callable[[float], None] = time.sleep,
) -> SciKernelLink:
    """The running SCI-build kernel over K-line, confirmed by StartCommunication.

    Also how to rejoin a kernel already running from an earlier session: nothing
    is sent but ``81``. If it does not answer, the line is put back at its
    previous speed before raising.
    """
    base_baud = transport.baud
    sleep(settle_s)
    transport.set_baud(kernel_baud)  # the kernel reads request bytes back to back
    link = SciKernelLink(transport, inter_request_s=inter_request_s, sleep=sleep)
    if not kernel_present(link):
        transport.set_baud(base_baud)
        raise KernelFlashError(f"no SCI kernel answered StartCommunication at {kernel_baud} baud")
    return link


def open_can_kernel_link(
    bus: can.BusABC,
    *,
    settle_s: float = 0.3,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> CanKernelLink:
    """The running CAN-build kernel over the can0 byte-pipe, confirmed by
    StartCommunication. The bus stays the caller's to shut down.

    A kernel left running by an earlier process may be stuck part-way through a
    message, so silence gets one :meth:`CanKernelLink.resync` before it counts as
    "no kernel". An ECM running its own program ignores that: ``55`` is no
    service it has.
    """
    sleep(settle_s)
    # Every other module's broadcast would otherwise be read and thrown away here.
    bus.set_filters([{"can_id": CAN_RESPONSE_ID, "can_mask": 0x7FF, "extended": False}])
    link = CanKernelLink(bus, sleep=sleep, clock=clock)
    if kernel_present(link):
        return link
    link.resync()
    if not kernel_present(link, timeout=CAN_RESYNC_SETTLE_S):
        raise KernelFlashError("no CAN kernel answered StartCommunication on the byte-pipe")
    return link


def _request_seed(
    transport: KlineTransport,
    link: SciKernelLink,
    levels: Sequence[int],
    boot_delay_seconds: float,
    start_comm_attempts: int,
    sleep: Callable[[float], None],
) -> tuple[int, bytes]:
    """Open the session and read a seed: the level that gave it, and its 4 bytes.

    The ECM refuses SecurityAccess for a while after boot (``7F 27 37``); retry
    after ``boot_delay_seconds`` rather than failing the seed on it. A level its
    program does not serve is ``7F 27 11``, answered before the attempt counter
    is looked at, so asking for the next one costs nothing. Any other refusal is
    about the ECM's state, not the level, and ends it.

    The reply's second byte is not checked: a patched program asked at ``03``
    still answers ``67 01``, the stock code's literal.
    """
    answers: list[str] = []
    for level in levels:
        seed = b""
        for _ in range(4):
            _start_communication(transport, start_comm_attempts, sleep)
            seed = link.xfer(bytes([0x27, level]))
            if seed[:3] != b"\x7f\x27\x37":
                break
            sleep(boot_delay_seconds)
        if seed[:1] == b"\x67" and len(seed) >= 6:
            return level, seed[2:6]
        answers.append(f"27 {level:02x} -> {seed[:6].hex(' ') or 'nothing'}")
        if seed[:3] != b"\x7f\x27\x11":
            break
    raise KernelFlashError(f"SecurityAccess seed not granted: {', '.join(answers)}")


def _start_communication(
    transport: KlineTransport, attempts: int, sleep: Callable[[float], None]
) -> None:
    last: Exception | None = None
    for _ in range(attempts):
        try:
            transport.start_communication()
            return
        except Exception as exc:  # noqa: BLE001  K-line StartCommunication is intermittent
            last = exc
            sleep(0.8)
    raise KernelFlashError(f"StartCommunication failed after {attempts} tries: {last}")


__all__ = [
    "CAN_REQUEST_ID",
    "CAN_RESPONSE_ID",
    "CanKernelLink",
    "FlashCompare",
    "FlashDifference",
    "FlashSector",
    "FlashWriter",
    "KernelFlashError",
    "KernelLink",
    "NPKERN_MAX_READ_STEP",
    "NPKERN_PAGE_SIZE",
    "KERNEL_INTER_REQUEST_S",
    "SCI_KERNEL_BAUD",
    "SCI_MAX_READ_STEP",
    "SciKernelLink",
    "cks_add8",
    "crc16",
    "decode_frame",
    "encode_frame",
    "flash_difference",
    "open_can_kernel_link",
    "open_sci_kernel_link",
    "upload_kernel",
    "kernel_present",
    "read_pointer_be32",
    "read_region",
    "reset_ecu",
    "plan_image_equality",
    "resolve_flash_plan",
]
