"""The Pi <-> STM32U575 link codec (docs/coprocessor-link.md, H09.2).

Typed frozen messages, frames, link headers and boot-gap blocks, every one
encoded and decoded as exact inverses and every malformed input refused with a
named error from :mod:`src.coprocessor_link.errors`. Pure bytes: no I/O, no
clock, no import of anything else of the project's but :mod:`src.refusal`.
"""

from src.coprocessor_link import bootgap, errors, frames, messages
from src.coprocessor_link.errors import PROTOCOL_VERSION, LinkError
from src.coprocessor_link.frames import (
    Frame,
    McuFlag,
    McuHeader,
    PiHeader,
    Transaction,
    crc16,
    crc32,
    decode_frame,
    decode_mcu_header,
    decode_pi_header,
    decode_transaction,
    encode_frame,
    encode_mcu_header,
    encode_pi_header,
    next_seq,
    transaction_length,
)

__all__ = [
    "PROTOCOL_VERSION",
    "Frame",
    "LinkError",
    "McuFlag",
    "McuHeader",
    "PiHeader",
    "Transaction",
    "bootgap",
    "crc16",
    "crc32",
    "decode_frame",
    "decode_mcu_header",
    "decode_pi_header",
    "decode_transaction",
    "encode_frame",
    "encode_mcu_header",
    "encode_pi_header",
    "errors",
    "frames",
    "messages",
    "next_seq",
    "transaction_length",
]
