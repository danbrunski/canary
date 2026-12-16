"""Every way the link codec refuses, each its own class with a stable reason.

The reasons are the ones ``docs/coprocessor-link.md`` §3.7 names, and the golden
vectors' ``refuse:`` field holds them verbatim (``tests/test_coprocessor_link_codec.py``).
Nothing here returns ``None`` for a bad input: a caller that wants to count a
failure by kind catches the class, and one that wants to log it reads ``reason``.

Layer 0: nothing here imports anything of the project's but :mod:`src.refusal`.
"""

from __future__ import annotations

from typing import ClassVar

from src.refusal import ReasonedRefusal

PROTOCOL_VERSION = 1


class LinkError(ReasonedRefusal):
    """Base of every codec refusal. ``reason`` is fixed per subclass."""

    REASON: ClassVar[str] = "link error"

    def __init__(self, detail: str) -> None:
        super().__init__(self.REASON, detail)


# ---- headers (§3.1, §3.2) -------------------------------------------------


class NoCoprocessorError(LinkError):
    """The MISO header was all ``00``: the buffer's pull-down, a dead or resetting MCU."""

    REASON = "no coprocessor (MISO idle)"


class HeaderError(LinkError):
    """A header whose magic, length, reserved bytes or CRC is wrong (not all ``00``)."""

    REASON = "link header error"


class VersionError(LinkError):
    """A header with a valid CRC announcing a protocol version this codec does not speak."""

    def __init__(self, detail: str, *, version: int) -> None:
        ReasonedRefusal.__init__(
            self, f"coprocessor protocol v{version}, expected v{PROTOCOL_VERSION}", detail
        )
        self.version = version


# ---- frames (§4) ----------------------------------------------------------


class FrameError(LinkError):
    """Base of the refusals of a frame's envelope (everything but its payload)."""

    REASON = "link frame error"


class TruncatedFrameError(FrameError):
    """Fewer bytes than the smallest frame, or than the frame's own length field says."""

    REASON = "link frame truncated"


class FrameLengthError(FrameError):
    """``payload_len`` over 1024, or disagreeing with the bytes given."""

    REASON = "link frame length"


class FrameCrcError(FrameError):
    """The CRC-32 over the frame does not match."""

    REASON = "link frame CRC"


class FrameSeqError(FrameError):
    """``seq`` 0, which means "none" and is never on a frame."""

    REASON = "link frame seq"


class UnknownTypeError(FrameError):
    """A frame with a valid CRC and a type this version does not define.

    The session layer counts and skips these (§5), so the sequence number rides
    along: the frame was otherwise intact.
    """

    REASON = "link unknown type"

    def __init__(self, detail: str, *, frame_type: int, seq: int) -> None:
        super().__init__(detail)
        self.frame_type = frame_type
        self.seq = seq


class WrongDirectionError(FrameError):
    """A known type on the wrong side: an MCU frame where a Pi frame was expected, or back."""

    REASON = "link wrong direction"

    def __init__(self, detail: str, *, frame_type: int, seq: int) -> None:
        super().__init__(detail)
        self.frame_type = frame_type
        self.seq = seq


class PayloadError(LinkError):
    """A frame whose envelope is sound and whose payload is not.

    The MCU answers these with a CMD_RESULT (§5.4), so each subclass names the
    code and the frame's type and ``seq`` are kept; ``offset`` is the payload
    byte the fault starts at (CMD_RESULT's ``detail`` for "bad value").
    """

    REASON = "link payload error"
    CMD_CODE: ClassVar[int] = 3

    def __init__(self, detail: str, *, frame_type: int, seq: int, offset: int = 0) -> None:
        super().__init__(detail)
        self.frame_type = frame_type
        self.seq = seq
        self.offset = offset


class BadSectionError(PayloadError):
    """SET_CONFIG / GET_CONFIG / CONFIG_REPORT naming a section that does not exist (code 1)."""

    REASON = "link bad section"
    CMD_CODE = 1


class PayloadLengthError(PayloadError):
    """A payload too short, or with bytes left over, for its type (code 2)."""

    REASON = "link bad length"
    CMD_CODE = 2


class FieldValueError(PayloadError):
    """A field outside its table: an enum value, a non-zero reserved byte, a bad magic (code 3)."""

    REASON = "link bad value"
    CMD_CODE = 3


# ---- building (encode) ----------------------------------------------------


class EncodeError(LinkError, ValueError):
    """A message that cannot be put on the wire: a field outside its width, a count mismatch."""

    REASON = "link field out of range"


# ---- boot-gap blocks (§7) -------------------------------------------------


class BootgapBlockError(LinkError):
    """A boot-gap block that is not a valid encoding-1 block."""

    REASON = "bootgap block invalid"


class BootgapBlockCrcError(BootgapBlockError):
    """A closed block whose record bytes do not match its header CRC."""

    REASON = "bootgap block CRC"
