"""H09.2: the link codec against the golden vectors and against bad input.

``tests/fixtures/coprocessor_link/vectors.yaml`` is the contract's other half
(docs/coprocessor-link.md §9; the firmware's framing passes the same file in
H09.10). Every valid case must decode to its stated fields and re-encode to
its bytes; every invalid case must be refused with the reason it names.
"""

from __future__ import annotations

import dataclasses
import random
import struct
from enum import IntEnum
from pathlib import Path
from typing import Any

import pytest

from src.coprocessor_link import (
    Frame,
    LinkError,
    McuFlag,
    McuHeader,
    PiHeader,
    bootgap,
    crc16,
    crc32,
    decode_frame,
    decode_mcu_header,
    decode_pi_header,
    decode_transaction,
    encode_frame,
    encode_mcu_header,
    encode_pi_header,
    errors,
    messages,
    next_seq,
    transaction_length,
)
from src.coprocessor_link.frames import staged_length_for
from src.yaml_load import load_yaml

VECTORS = load_yaml(
    (Path(__file__).parent / "fixtures" / "coprocessor_link" / "vectors.yaml").read_text()
)
CASES: list[dict[str, Any]] = VECTORS["cases"]
VALID = [c for c in CASES if c["valid"]]
INVALID = [c for c in CASES if not c["valid"]]

#: Keys a vector states that the dataclass derives from other fields instead of storing.
DERIVED = {
    "section",
    "n",
    "n_sets",
    "n_words",
    "tx_len",
    "dlc",
    "status_name",
}


def _plain(value: Any) -> Any:
    """A message (or part of one) in the shape the vectors use: ints, lists, ``*_hex``."""
    if isinstance(value, IntEnum):
        return int(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        out: dict[str, Any] = {}
        for f in dataclasses.fields(value):
            v = getattr(value, f.name)
            if isinstance(v, bytes):
                out[f.name + "_hex"] = v.hex()
            elif isinstance(v, tuple) and v and all(isinstance(x, bytes) for x in v):
                out[f.name + "_hex"] = [x.hex() for x in v]
            else:
                out[f.name] = _plain(v)
        for derived in DERIVED:
            if hasattr(value, derived) and derived not in out:
                out[derived] = _plain(getattr(value, derived))
        return out
    if isinstance(value, tuple | list):
        return [_plain(v) for v in value]
    return value


def _stated(case: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = case["decoded"]["fields"]
    return fields


def _hex(case: dict[str, Any], key: str = "hex") -> bytes:
    return bytes.fromhex(case[key])


def _id(case: dict[str, Any]) -> str:
    return str(case["name"])


# ---- CRCs -----------------------------------------------------------------


def test_the_crc_check_values_hold() -> None:
    for name, fn in (("crc16_ccitt_false", crc16), ("crc32_iso_hdlc", crc32)):
        spec = VECTORS["crc_checks"][name]
        assert fn(spec["input_ascii"].encode()) == spec["value"], name


# ---- the golden vectors ---------------------------------------------------


def _headers() -> list[dict[str, Any]]:
    return [c for c in VALID if c["kind"] in ("mcu_header", "pi_header")]


@pytest.mark.parametrize("case", _headers(), ids=_id)
def test_valid_headers_decode_and_reencode(case: dict[str, Any]) -> None:
    raw = _hex(case)
    stated = case["decoded"]
    if case["kind"] == "mcu_header":
        header = decode_mcu_header(raw)
        for key in ("flags", "staged_len", "next_len", "pi_ack_seq", "boot_id", "rx_rejects"):
            assert getattr(header, key) == stated[key], key
        assert header.queued == stated["queued"]
        assert list(header.flag_names) == stated["flag_names"]
        assert encode_mcu_header(header) == raw
    else:
        pi = decode_pi_header(raw)
        assert (pi.flags, pi.pi_frame_len, pi.mcu_last_seq) == (
            stated["flags"],
            stated["pi_frame_len"],
            stated["mcu_last_seq"],
        )
        assert encode_pi_header(pi) == raw


def _frames() -> list[dict[str, Any]]:
    return [c for c in VALID if c["kind"] == "frame"]


@pytest.mark.parametrize("case", _frames(), ids=_id)
def test_valid_frames_decode_to_their_fields_and_reencode(case: dict[str, Any]) -> None:
    raw = _hex(case)
    direction = messages.Direction[case["direction"].upper()]
    frame = decode_frame(raw, expect=direction)
    stated = case["decoded"]
    assert frame.type == stated["type"]
    assert frame.type_name == stated["type_name"]
    assert frame.flags == stated["flags"]
    assert frame.seq == stated["seq"]
    assert len(frame.message.encode_payload()) == stated["payload_len"]
    got = _plain(frame.message)
    for key, want in _stated(case).items():
        assert key in got, (
            f"{frame.type_name}: the vector states {key!r}, the message has no such field"
        )
        assert got[key] == want, f"{frame.type_name}.{key}"
    assert encode_frame(frame) == raw


def test_the_vectors_cover_every_message_type() -> None:
    covered = {c["decoded"]["type"] for c in _frames()}
    assert covered == set(messages.message_types())
    assert len(covered) == 23


def _blocks() -> list[dict[str, Any]]:
    return [c for c in VALID if c["kind"] == "bootgap_block"]


@pytest.mark.parametrize("case", _blocks(), ids=_id)
def test_bootgap_blocks_decode_and_reencode(case: dict[str, Any]) -> None:
    raw = _hex(case)
    stated = case["decoded"]
    block = bootgap.decode_block(raw)
    h = block.header
    assert (h.flags, h.block_seq, h.base_us, h.used, h.n_records, h.crc) == (
        stated["flags"],
        stated["block_seq"],
        stated["base_us"],
        stated["used"],
        stated["n_records"],
        stated["crc"],
    )
    assert list(h.flag_names) == stated["flag_names"]
    frames = [r for r in block.records if isinstance(r, bootgap.FullRecord | bootgap.DeltaRecord)]
    expanded = block.can_frames()
    assert len(expanded) == len(frames)
    for want, rec in zip(stated["records"], block.records, strict=True):
        assert want["dt"] == rec.dt
        match want["kind"]:
            case "FULL":
                assert isinstance(rec, bootgap.FullRecord)
                assert (rec.index, rec.id, rec.extended, rec.dlc) == (
                    want["index"],
                    want["id"],
                    want["extended"],
                    want["dlc"],
                )
                assert rec.data.hex() == want["data_hex"]
            case "DELTA":
                assert isinstance(rec, bootgap.DeltaRecord)
                assert (rec.index, rec.mask) == (want["index"], want["mask"])
                assert rec.changed.hex() == want["changed_hex"]
                # the expanded frame is the result the vector states
                assert any(f.data.hex() == want["result_hex"] for f in expanded)
            case "ANALOG":
                assert isinstance(rec, bootgap.AnalogRecord)
                assert (rec.index, rec.mask, list(rec.codes)) == (
                    want["index"],
                    want["mask"],
                    want["codes"],
                )
            case "EVENT" if want["event"] == "FIFO_LOST":
                assert rec == bootgap.FifoLostEvent(want["dt"], want["count"])
            case "EVENT" if want["event"] == "PAD":
                assert rec == bootgap.PadEvent(want["dt"])
            case other:
                pytest.fail(f"the test does not know record {other}")
    assert bootgap.encode_block(h.flags, h.block_seq, h.base_us, block.records) == raw


def test_the_bootgap_chunk_vector_carries_that_block() -> None:
    block = next(c for c in _blocks())
    chunk = next(c for c in _frames() if c["name"] == "mcu_bootgap_chunk")
    msg = decode_frame(_hex(chunk)).message
    assert isinstance(msg, messages.BootgapChunk)
    assert msg.data == _hex(block)


def _transactions() -> list[dict[str, Any]]:
    return [c for c in VALID if c["kind"] == "transaction"]


@pytest.mark.parametrize("case", _transactions(), ids=_id)
def test_transactions_decode_and_rebuild_byte_for_byte(case: dict[str, Any]) -> None:
    mosi, miso = _hex(case, "mosi_hex"), _hex(case, "miso_hex")
    assert len(mosi) == len(miso) == case["length"]
    txn = decode_transaction(mosi, miso)
    stated = case["decoded"]
    if stated.get("pi_frame") is None:
        assert txn.pi_frame is None
    else:
        assert txn.pi_frame is not None
        assert (txn.pi_frame.type, txn.pi_frame.seq) == (
            stated["pi_frame"]["type"],
            stated["pi_frame"]["seq"],
        )
    if stated.get("mcu_frame") is None:
        assert txn.mcu_frame is None
    else:
        assert txn.mcu_frame is not None
        assert (txn.mcu_frame.type, txn.mcu_frame.seq) == (
            stated["mcu_frame"]["type"],
            stated["mcu_frame"]["seq"],
        )
    for side, header in (("pi_header", txn.pi_header), ("mcu_header", txn.mcu_header)):
        for key, want in stated.get(side, {}).items():
            assert getattr(header, key) == want, f"{side}.{key}"
    # rebuilt from the decoded parts
    pi_bytes = encode_frame(txn.pi_frame) if txn.pi_frame else b""
    mcu_bytes = encode_frame(txn.mcu_frame) if txn.mcu_frame else b""
    assert (encode_pi_header(txn.pi_header) + pi_bytes).ljust(case["length"], b"\0") == mosi
    assert (encode_mcu_header(txn.mcu_header) + mcu_bytes).ljust(case["length"], b"\0") == miso


@pytest.mark.parametrize("case", INVALID, ids=_id)
def test_invalid_vectors_are_refused_with_their_named_reason(case: dict[str, Any]) -> None:
    raw = _hex(case)
    if case["kind"] == "mcu_header":
        decode = decode_mcu_header
    else:
        direction = messages.Direction[case["direction"].upper()]

        def decode(data: bytes) -> Any:
            return decode_frame(data, expect=direction)

    with pytest.raises(LinkError) as caught:
        decode(raw)
    assert caught.value.reason == case["refuse"]


def test_every_refusal_class_named_by_a_vector_is_distinct() -> None:
    kinds = {c["refuse"] for c in INVALID}
    assert len(kinds) == len(INVALID) == 4


# ---- refusals the vectors do not cover ------------------------------------


def _frame_bytes(frame_type: int, payload: bytes, seq: int = 1, flags: int = 0) -> bytes:
    body = struct.pack("<BBHH", frame_type, flags, seq, len(payload)) + payload
    return body + struct.pack("<I", crc32(body))


def test_an_unknown_type_with_a_good_crc_is_named_and_keeps_its_seq() -> None:
    with pytest.raises(errors.UnknownTypeError) as caught:
        decode_frame(_frame_bytes(0x3F, b"\x01\x02", seq=9))
    assert (caught.value.frame_type, caught.value.seq) == (0x3F, 9)
    assert caught.value.reason == "link unknown type"


def test_a_corrupt_unknown_type_is_a_crc_error_not_an_unknown_type() -> None:
    raw = bytearray(_frame_bytes(0x3F, b"\x01\x02"))
    raw[-1] ^= 1
    with pytest.raises(errors.FrameCrcError):
        decode_frame(bytes(raw))


def test_a_wrong_payload_len_is_a_length_error() -> None:
    good = _frame_bytes(0x01, b"")
    with pytest.raises(errors.FrameLengthError):
        decode_frame(good + b"\x00")
    with pytest.raises(errors.TruncatedFrameError):
        decode_frame(good[:-1] if False else _frame_bytes(0x04, b"")[:9])
    over = struct.pack("<BBHH", 0x84, 0, 1, 1025) + bytes(1025)
    with pytest.raises(errors.FrameLengthError, match="1025"):
        decode_frame(over + struct.pack("<I", crc32(over)))
    # payload_len says more than was given
    short = struct.pack("<BBHH", 0x80, 0, 1, 100) + bytes(10)
    with pytest.raises(errors.TruncatedFrameError):
        decode_frame(short + struct.pack("<I", crc32(short)))


def test_seq_zero_is_refused() -> None:
    with pytest.raises(errors.FrameSeqError):
        decode_frame(_frame_bytes(0x01, b"", seq=0))
    with pytest.raises(errors.EncodeError):
        Frame(0, messages.GetStatus())


def test_a_frame_from_the_wrong_side_is_refused() -> None:
    raw = encode_frame(Frame(3, messages.GetStatus()))
    with pytest.raises(errors.WrongDirectionError):
        decode_frame(raw, expect=messages.Direction.MCU_TO_PI)
    assert decode_frame(raw, expect=messages.Direction.PI_TO_MCU).seq == 3


@pytest.mark.parametrize(
    ("frame_type", "payload", "error", "code"),
    [
        (0x03, b"\x09", errors.BadSectionError, 1),  # GET_CONFIG, no section 9
        (0x02, b"\x09\x00\x01\x00", errors.BadSectionError, 1),  # SET_CONFIG, no section 9
        (0x01, b"\x00", errors.PayloadLengthError, 2),  # GET_STATUS takes none
        (0x05, b"\x00\x00\x00\x00", errors.PayloadLengthError, 2),  # BOOTGAP_READ cut short
        (0x05, struct.pack("<HHH", 0, 0, 1001), errors.FieldValueError, 3),  # length over 1000
        (0x07, b"XXXX", errors.FieldValueError, 3),  # RESET without its magic
        (0x10, b"\x07", errors.FieldValueError, 3),  # KLINE_SET_MODE 7
        (0x02, b"\x05\x02\x01\x00" + bytes(8), errors.FieldValueError, 3),  # persist 2
        (0x8A, b"\x01\xff\xfe", errors.FieldValueError, 3),  # LOG not UTF-8
        (0x87, b"\x00" * 11, errors.PayloadLengthError, 2),
    ],
)
def test_payload_faults_carry_the_cmd_result_code(
    frame_type: int, payload: bytes, error: type[errors.PayloadError], code: int
) -> None:
    with pytest.raises(error) as caught:
        decode_frame(_frame_bytes(frame_type, payload, seq=5))
    assert error.CMD_CODE == code
    assert (caught.value.frame_type, caught.value.seq) == (frame_type, 5)


def test_a_value_error_names_the_payload_offset() -> None:
    with pytest.raises(errors.FieldValueError) as caught:
        decode_frame(_frame_bytes(0x02, b"\x05\x02\x01\x00" + bytes(8)))
    assert caught.value.offset == 1  # the persist byte


def test_a_reserved_byte_that_is_not_zero_is_refused_not_dropped() -> None:
    can = messages.CanConfig(500000, 875, 1).encode()
    dirty = can[:-1] + b"\x01"
    payload = b"\x01\x01\x07\x00" + dirty
    with pytest.raises(errors.FieldValueError, match="reserved"):
        decode_frame(_frame_bytes(0x02, payload))


def test_witness_data_must_be_zero_padded_past_dlc() -> None:
    entry = struct.pack("<IIB8s", 0, 0x1F9, 2, b"\x01\x02\x00\x00\x00\x00\x00\x09")
    payload = struct.pack("<QB", 0, 1) + entry
    with pytest.raises(errors.FieldValueError, match="zero-padded"):
        decode_frame(_frame_bytes(0x85, payload))


@pytest.mark.parametrize(
    "build",
    [
        lambda: messages.BootgapRead(0, 0, 1001),
        lambda: messages.Reset(1),
        lambda: messages.AdcBlock(0, 1000, 2000, 0b11, ((1, 2, 3),)),
        lambda: messages.AdcConfig(1, 1, (1, 2), 1, 1, 1, 1),
        lambda: messages.ImuBlock(0, 0, 0, (b"short",)),
        lambda: messages.WitnessEntry(0, 1, False, bytes(9)),
        lambda: messages.GetConfig(99),
        lambda: encode_frame(Frame(1, messages.PpsEdge(-1, 0))),
        lambda: encode_frame(Frame(1, messages.PpsEdge(0, 1 << 32))),
        lambda: encode_frame(Frame(1, messages.Log(messages.LogLevel.INFO, "x" * 1100))),
        lambda: encode_frame(Frame(70000, messages.GetStatus())),
        lambda: messages.witness_id(0x800),
        lambda: bootgap.encode_varint(-1),
    ],
)
def test_building_an_unencodable_message_is_an_encode_error(build: Any) -> None:
    with pytest.raises(errors.EncodeError):
        build()


def test_an_encode_error_is_also_a_value_error() -> None:
    assert issubclass(errors.EncodeError, ValueError)


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b"", errors.HeaderError),
        (bytes(15), errors.HeaderError),
        (b"XX" + bytes(14), errors.HeaderError),
    ],
)
def test_short_or_unmarked_headers_are_header_errors(raw: bytes, error: type[LinkError]) -> None:
    with pytest.raises(error):
        decode_mcu_header(raw)


def test_a_flipped_header_bit_is_a_header_error_never_a_version_error() -> None:
    good = bytearray(encode_mcu_header(McuHeader(0x46, 0, 0, 0, 6699)))
    good[2] = 2  # the version byte, CRC now stale
    with pytest.raises(errors.HeaderError):
        decode_mcu_header(bytes(good))


def test_the_version_error_carries_the_version() -> None:
    case = next(c for c in INVALID if c["name"] == "invalid_mcu_header_version")
    with pytest.raises(errors.VersionError) as caught:
        decode_mcu_header(_hex(case))
    assert caught.value.version == 2


def test_the_pi_header_checks_what_the_mcu_header_checks() -> None:
    good = encode_pi_header(PiHeader(0, 0))
    with pytest.raises(errors.NoCoprocessorError):
        decode_pi_header(bytes(16))
    with pytest.raises(errors.HeaderError):
        decode_pi_header(b"CN" + good[2:])
    stale = bytearray(good)
    stale[8] = 1  # a reserved byte, CRC now stale
    with pytest.raises(errors.HeaderError):
        decode_pi_header(bytes(stale))
    dirty = bytearray(good[:14])
    dirty[8] = 1
    crc = struct.pack("<H", crc16(bytes(dirty)))
    with pytest.raises(errors.HeaderError, match="reserved"):
        decode_pi_header(bytes(dirty) + crc)


def test_a_cut_short_pi_frame_is_refused_and_a_cut_short_mcu_frame_is_not_delivered() -> None:
    cmd = Frame(2, messages.GetStatus())
    raw = encode_frame(cmd)
    pi = encode_pi_header(PiHeader(len(raw), 0)) + raw
    mcu_frame = encode_frame(Frame(1, messages.PpsEdge(5, 1)))
    mcu = encode_mcu_header(McuHeader(0, len(mcu_frame), 0, 0, 1)) + mcu_frame
    with pytest.raises(errors.TruncatedFrameError):
        decode_transaction(pi[:-1], mcu)
    txn = decode_transaction(pi, mcu[:20])  # clocked 20 bytes of a 16 + 22
    assert txn.mcu_frame is None
    assert txn.mcu_header.staged_len == len(mcu_frame)


def test_a_delivered_mcu_frame_that_fails_its_crc_is_named() -> None:
    mcu_frame = bytearray(encode_frame(Frame(1, messages.PpsEdge(5, 1))))
    mcu_frame[8] ^= 0x01
    miso = encode_mcu_header(McuHeader(0, len(mcu_frame), 0, 0, 1)) + bytes(mcu_frame)
    with pytest.raises(errors.FrameCrcError):
        decode_transaction(encode_pi_header(PiHeader(0, 0)) + bytes(4), miso)


def test_the_all_zero_miso_is_no_coprocessor_in_a_transaction() -> None:
    with pytest.raises(errors.NoCoprocessorError):
        decode_transaction(encode_pi_header(PiHeader(0, 0)), bytes(16))


# ---- sequence numbers and sizing (§3.4, §3.5) -----------------------------


def test_sequence_numbers_wrap_to_one_never_zero() -> None:
    assert next_seq(1) == 2
    assert next_seq(65534) == 65535
    assert next_seq(65535) == 1
    assert next_seq(0) == 1


def test_a_transaction_is_sized_to_the_longer_frame_and_rounded_to_four() -> None:
    assert transaction_length(0, 0) == 16  # a poll
    assert transaction_length(16, 0) == 32
    assert transaction_length(0, 22) == 40  # the vector's SET_CONFIG: 16 + 22 = 38 -> 40
    assert transaction_length(1034, 0) == 1052  # the largest, §4
    assert transaction_length(5, 6) == 24


def test_s_is_next_len_only_when_the_staged_frame_was_clocked_whole() -> None:
    header = McuHeader(0, staged_len=16, next_len=40, pi_ack_seq=0, boot_id=1)
    assert staged_length_for(None, 0) == 0
    assert staged_length_for(header, 16) == 16  # a poll did not clock the frame: still staged
    assert staged_length_for(header, 31) == 16  # clocked 15 of its 16 bytes: still staged
    assert staged_length_for(header, 32) == 40  # clocked it whole: the next one is staged


def test_the_flag_bits_are_the_spec_s() -> None:
    assert [(f.name, f.value) for f in McuFlag] == [
        ("DATA_PENDING", 1),
        ("CONFIG_VALID", 2),
        ("BOOTGAP_RECORDING", 4),
        ("BOOTGAP_FROZEN", 8),
        ("KLINE_COMMAND", 16),
        ("DROPS", 32),
        ("FRESH_BOOT", 64),
    ]


# ---- boot-gap blocks ------------------------------------------------------


def _small_block(**kw: Any) -> bytes:
    records = kw.pop(
        "records",
        (
            bootgap.FullRecord(0, 0, 0x1F9, False, bytes(8)),
            bootgap.DeltaRecord(0, 10, 0b101, b"\x01\x02"),
            bootgap.AnalogRecord(5, 0b11, (1, 2)),
        ),
    )
    return bootgap.encode_block(kw.pop("flags", 0b101), 0, 1000, records)


def test_a_slot_with_trailing_bytes_decodes_like_the_block_alone() -> None:
    block = _small_block()
    slot = block + bytes(bootgap.SLOT_BYTES - len(block))
    assert bootgap.decode_block(slot) == bootgap.decode_block(block)


def test_a_flipped_record_byte_in_a_closed_block_is_a_crc_error() -> None:
    raw = bytearray(_small_block())
    raw[30] ^= 0x10
    with pytest.raises(errors.BootgapBlockCrcError):
        bootgap.decode_block(bytes(raw))


def test_an_open_block_has_crc_zero() -> None:
    raw = _small_block(flags=0b001)
    assert bootgap.decode_block(raw).header.crc == 0
    bad = bytearray(raw)
    bad[20] = 1
    with pytest.raises(errors.BootgapBlockError, match="open block"):
        bootgap.decode_block(bytes(bad))


def test_a_delta_with_no_full_before_it_is_refused() -> None:
    with pytest.raises(errors.BootgapBlockError, match="no FULL"):
        _small_block(records=(bootgap.DeltaRecord(3, 0, 1, b"\x01"),))


def test_a_delta_on_a_shorter_frame_is_refused() -> None:
    with pytest.raises(errors.BootgapBlockError, match="byte 5"):
        _small_block(
            records=(
                bootgap.FullRecord(0, 0, 0x100, False, bytes(2)),
                bootgap.DeltaRecord(0, 1, 1 << 5, b"\x01"),
            )
        )


def test_bytes_after_the_pad_are_refused() -> None:
    body = bootgap.encode_record(bootgap.PadEvent(0)) + b"\x00"
    header = bootgap.BlockHeader(0b001, 0, 0, len(body), 2, 0)
    with pytest.raises(errors.BootgapBlockError, match="PAD"):
        bootgap.decode_block(bootgap.encode_block_header(header) + body)


def test_wrong_block_magic_encoding_and_counts_are_refused() -> None:
    raw = bytearray(_small_block())
    for offset, value, match in ((0, 0x58, "magic"), (2, 2, "encoding"), (18, 9, "records")):
        bad = bytearray(raw)
        bad[offset] = value
        with pytest.raises(errors.BootgapBlockError, match=match):
            bootgap.decode_block(bytes(bad))


def test_a_non_shortest_varint_is_refused_because_it_would_not_reencode() -> None:
    with pytest.raises(errors.BootgapBlockError, match="shortest"):
        bootgap.decode_varint(b"\x80\x00", 0)
    assert bootgap.decode_varint(bootgap.encode_varint(2**40 + 5), 0)[0] == 2**40 + 5


def test_the_index_table_is_per_block_and_63_assigns_none() -> None:
    records = (
        bootgap.FullRecord(bootgap.NO_INDEX, 0, 0x300, False, b"\x01"),
        bootgap.FullRecord(2, 4, 0x301, True, b"\x02\x03", rtr=True),
    )
    block = bootgap.decode_block(_small_block(records=records))
    frames = block.can_frames()
    assert [f.index for f in frames] == [None, 2]
    assert [(f.t_us, f.id, f.extended, f.rtr) for f in frames] == [
        (1000, 0x300, False, False),
        (1004, 0x301, True, True),
    ]


# ---- properties over everything -------------------------------------------


def test_any_single_bit_flip_in_a_valid_frame_is_a_named_refusal() -> None:
    for case in _frames():
        raw = _hex(case)
        for bit in range(0, len(raw) * 8, 7):
            corrupt = bytearray(raw)
            corrupt[bit // 8] ^= 1 << (bit % 8)
            with pytest.raises(LinkError):
                decode_frame(bytes(corrupt))


def test_random_payloads_either_refuse_by_name_or_reencode_exactly() -> None:
    rng = random.Random(0xC0DE)
    accepted = 0
    for frame_type in messages.message_types():
        for _ in range(300):
            payload = bytes(
                rng.randrange(256) for _ in range(rng.choice([0, 1, 2, 4, 6, 9, 12, 20, 50]))
            )
            raw = _frame_bytes(frame_type, payload, seq=rng.randrange(1, 65536))
            try:
                frame = decode_frame(raw)
            except errors.PayloadError:
                continue
            accepted += 1
            assert encode_frame(frame) == raw, messages.type_name(frame_type)
    assert accepted > 100  # the property was exercised, not only refused


def test_every_prefix_of_a_valid_frame_is_refused_by_name() -> None:
    for case in _frames():
        raw = _hex(case)
        for cut in range(len(raw)):
            with pytest.raises(LinkError):
                decode_frame(raw[:cut])


def test_random_headers_never_raise_anything_but_a_link_error() -> None:
    rng = random.Random(7)
    for _ in range(2000):
        raw = bytes(rng.randrange(256) for _ in range(16))
        for decode in (decode_mcu_header, decode_pi_header):
            try:
                decode(raw)
            except LinkError:
                pass


def test_frame_dataclasses_are_frozen() -> None:
    frame = Frame(1, messages.GetStatus())
    with pytest.raises(dataclasses.FrozenInstanceError):
        frame.seq = 2  # type: ignore[misc]
    for cls in messages.message_types().values():
        assert cls.__dataclass_params__.frozen  # type: ignore[attr-defined]
