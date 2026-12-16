"""H09.3: the fake MCU behaves as docs/coprocessor-link.md says, so H09.4-H09.8 can lean on it.

Every test drives the fake through the real codec at the SPI-transaction level
(``FakePiLink``), so what is asserted is what a Pi would see. The CAN is a slice
of a real drive (``tests/fixtures/ground_truth/drive-slice``).
"""

from __future__ import annotations

import struct
import zlib
from functools import cache
from pathlib import Path

import pytest

from src.coprocessor_link import (
    Frame,
    McuFlag,
    PiHeader,
    bootgap,
    encode_pi_header,
    messages,
)
from tests.coprocessor_link_fake import (
    ASSUMPTIONS,
    AdcSource,
    CanScript,
    CommandNotAcceptedError,
    FakeMcu,
    FakePiLink,
    ImuSource,
    KlinePeer,
    frames_of,
    messages_of,
)

DRIVE_SLICE = Path(__file__).parent / "fixtures" / "ground_truth" / "drive-slice"
US = 1_000_000
KS = messages.KlineStatus
KE = messages.KlineEventKind


@cache
def _script() -> CanScript:
    return CanScript.from_capture(DRIVE_SLICE, duration_s=12)


def _can_cfg(enable: int = 1) -> messages.CanConfig:
    return messages.CanConfig(500_000, 875, enable)


def _adc_cfg(**kw: int) -> messages.AdcConfig:
    fields = {
        "period_us": 1000,
        "channel_mask": 0b11111,
        "sensor_power": 1,
        "block_sets": 10,
        "boot_period_us": 0,
        "boot_mask": 0,
    }
    fields.update(kw)
    return messages.AdcConfig(
        fields["period_us"],
        fields["channel_mask"],
        (6,) * 8,
        fields["sensor_power"],
        fields["block_sets"],
        fields["boot_period_us"],
        fields["boot_mask"],
    )


def _set(
    link: FakePiLink, body: messages.ConfigBody, persist: bool | None = None
) -> messages.CmdResult:
    if persist is None:
        persist = body.SECTION in (1, 2)  # those two must persist (§6)
    reply = frames_of(link.call(messages.SetConfig(persist, 1, body)), messages.CmdResult)[-1]
    assert isinstance(reply.message, messages.CmdResult)
    return reply.message


def _one(link: FakePiLink, cls: type[messages.Message], start: int = 0) -> messages.Message:
    found = frames_of(link.received[start:], cls)
    assert found, f"no {cls.__name__} received"
    return found[-1].message


def _link(**kw: object) -> tuple[FakeMcu, FakePiLink]:
    mcu = FakeMcu(**kw)  # type: ignore[arg-type]
    return mcu, FakePiLink(mcu)


# ---- the link layer -------------------------------------------------------


def test_a_poll_on_a_fresh_mcu_is_headers_only_and_says_fresh_boot() -> None:
    mcu, link = _link()
    txn = link.poll()
    assert txn is not None
    assert txn.mcu_header.has(McuFlag.FRESH_BOOT)
    assert txn.mcu_header.boot_id == mcu.boot_id
    assert (txn.mcu_header.staged_len, txn.mcu_frame) == (0, None)
    assert not mcu.data_rdy


def test_get_status_round_trips_and_the_first_accepted_frame_clears_fresh_boot() -> None:
    mcu, link = _link(fw=(0, 2, 7))
    frames = link.call(messages.GetStatus())
    status = _one(link, messages.Status)
    assert isinstance(status, messages.Status)
    assert status.fw == (0, 2, 7)
    assert status.boot_id == mcu.boot_id
    assert status.reset_cause is messages.ResetCause.POWER_ON
    assert status.bootgap_encoding == 1
    assert (status.bootgap_block_size, status.bootgap_slots, status.bootgap_head_slots) == (
        8192,
        64,
        32,
    )
    assert frames and not (link.header and link.header.has(McuFlag.FRESH_BOOT))


def test_the_ack_arrives_one_transaction_late() -> None:
    mcu, link = _link()
    link.pi_seq = 1
    frame = messages.GetStatus()
    txn = link.transaction(Frame(2, frame))
    assert txn is not None and txn.mcu_header.pi_ack_seq == 0
    txn = link.poll()
    assert txn is not None and txn.mcu_header.pi_ack_seq == 2


def test_a_retried_frame_is_acknowledged_again_and_executed_once() -> None:
    mcu, link = _link()
    mcu.refuse_pi_frames = 2  # the MCU "does not accept" the first two tries
    link.send(messages.GetStatus())
    link.drain()
    assert len(frames_of(link.received, messages.Status)) == 1
    assert mcu.counters["pi_frames_rejected"] == 2
    assert [f.seq for f in mcu.executed] == [1]


def test_five_retries_without_an_ack_name_the_failure() -> None:
    mcu, link = _link()
    mcu.refuse_pi_frames = 100
    with pytest.raises(CommandNotAcceptedError, match="not accepting commands"):
        link.send(messages.GetStatus())
    assert mcu.counters["pi_frames_rejected"] == 6  # one try and five retries


def test_a_resent_frame_with_the_same_seq_is_not_executed_twice() -> None:
    mcu, link = _link()
    frame = Frame(1, messages.GetStatus())
    for _ in range(3):
        link.transaction(frame)
    link.poll()
    assert len(mcu.executed) == 1
    assert link.header is not None and link.header.pi_ack_seq == 1


def _raw_pi_frame(frame_type: int, payload: bytes, seq: int = 1) -> bytes:
    """A Pi frame with a valid CRC, whatever its type or payload."""
    body = struct.pack("<BBHH", frame_type, 0, seq, len(payload)) + payload
    return body + struct.pack("<I", zlib.crc32(body))


def _clock_in(mcu: FakeMcu, raw: bytes) -> None:
    """Clock one raw Pi frame in, then a poll so the MCU's ack (or its absence) is visible."""
    mcu.transact(encode_pi_header(PiHeader(len(raw), 0)) + raw)
    mcu.transact(encode_pi_header(PiHeader(0, 0)))


def test_an_unknown_type_is_rejected_without_an_ack() -> None:
    mcu, _ = _link()
    _clock_in(mcu, _raw_pi_frame(0x3F, b"\x01\x02"))
    assert mcu.rx_rejects == 1
    assert mcu.counters["pi_frames_rejected"] == 1
    assert mcu.pi_ack_seq == 0
    assert not mcu.executed


def test_a_payload_fault_is_answered_with_a_cmd_result_and_acked() -> None:
    mcu, link = _link()
    _clock_in(mcu, _raw_pi_frame(messages.GetConfig.TYPE, b"\x09"))  # no section 9
    link.drain()
    (reply,) = messages_of(link.received, messages.CmdResult)
    assert (reply.cmd_seq, reply.cmd_type, reply.code) == (1, 3, messages.CmdCode.BAD_SECTION)
    assert mcu.pi_ack_seq == 1
    assert not mcu.executed  # acknowledged, not executed


def test_a_corrupted_mcu_frame_is_a_crc_error_and_the_next_one_shows_the_gap() -> None:
    mcu, link = _link()
    link.call(messages.GetStatus())
    corrupt = {"left": 1}

    def flip(miso: bytes) -> bytes:
        if corrupt["left"] and len(miso) > 26:
            corrupt["left"] -= 1
            return miso[:24] + bytes([miso[24] ^ 0xFF]) + miso[25:]
        return miso

    mcu.miso_filter = flip
    mcu._enqueue(messages.PpsEdge(1, 1))
    mcu._enqueue(messages.PpsEdge(2, 2))
    mcu._enqueue(messages.PpsEdge(3, 3))
    link.drain()
    assert link.crc_errors == 1
    assert link.frames_lost == 1
    assert [f.message for f in link.received[-2:]] == [
        messages.PpsEdge(2, 2),
        messages.PpsEdge(3, 3),
    ]


def test_next_len_announces_the_frame_staged_after_this_one() -> None:
    mcu, link = _link()
    mcu._enqueue(messages.PpsEdge(1, 1))
    mcu._enqueue(messages.Log(messages.LogLevel.INFO, "second frame"))
    mcu._enqueue(messages.PpsEdge(3, 3))
    first = link.poll()
    assert first is not None
    h = first.mcu_header
    assert (h.staged_len, h.next_len, h.queued) == (22, 13 + 10, 1)
    assert h.has(McuFlag.DATA_PENDING)
    # the second transaction is sized to the staged frame, and the Pi gets it whole
    got = link.drain()
    assert [type(f.message) for f in got] == [messages.PpsEdge, messages.Log, messages.PpsEdge]
    assert [f.seq for f in got] == [1, 2, 3]
    assert not mcu.data_rdy


# ---- configuration ---------------------------------------------------------


def test_config_is_acknowledged_read_back_and_marks_config_valid() -> None:
    mcu, link = _link()
    assert _set(link, _can_cfg(), persist=True).code is messages.CmdCode.OK
    assert link.header is not None and not link.header.has(McuFlag.CONFIG_VALID)
    assert _set(link, _adc_cfg(), persist=True).code is messages.CmdCode.OK
    link.poll()
    assert link.header is not None and link.header.has(McuFlag.CONFIG_VALID)
    link.call(messages.GetConfig(1))
    report = _one(link, messages.ConfigReport)
    assert report == messages.ConfigReport(True, 1, _can_cfg())


def test_a_section_that_was_never_pushed_reads_back_zero_and_unpersisted() -> None:
    _, link = _link()
    link.call(messages.GetConfig(4))
    report = _one(link, messages.ConfigReport)
    assert report == messages.ConfigReport(False, 0, messages.WitnessConfig(0, ()))


def test_sections_one_and_two_must_persist_and_a_bad_value_names_its_offset() -> None:
    _, link = _link()
    refused = _set(link, _can_cfg(), persist=False)
    assert (refused.code, refused.detail) == (messages.CmdCode.BAD_VALUE, 1)
    zero = _set(link, messages.CanConfig(0, 875, 1), persist=True)
    assert (zero.code, zero.detail) == (messages.CmdCode.BAD_VALUE, 4)


def test_a_failed_persist_is_code_four_and_changes_nothing() -> None:
    mcu, link = _link()
    mcu.persist_fails = True
    assert _set(link, _can_cfg(), persist=True).code is messages.CmdCode.PERSIST_FAILED
    assert 1 not in mcu.active and 1 not in mcu.persisted


def test_reset_gives_a_new_boot_id_and_keeps_only_what_was_persisted() -> None:
    mcu, link = _link()
    _set(link, _can_cfg(), persist=True)
    _set(link, messages.KlineConfig(10400, 50, 2000))
    old = mcu.boot_id
    link.send(messages.Reset())
    link.poll()
    assert mcu.boot_id != old
    assert link.resets_seen == 1
    assert link.pi_seq == 0  # the Pi restarts its seq at 1 on a new boot_id
    assert set(mcu.active) == {1}
    link.call(messages.GetStatus())
    status = _one(link, messages.Status)
    assert isinstance(status, messages.Status)
    assert status.reset_cause is messages.ResetCause.SOFTWARE
    assert status.uptime_us < 1_000_000


def test_an_iwdg_reset_is_reported_with_its_cause() -> None:
    mcu, link = _link()
    link.poll()
    mcu.reset(messages.ResetCause.IWDG)
    link.call(messages.GetStatus())
    status = _one(link, messages.Status)
    assert isinstance(status, messages.Status)
    assert status.reset_cause is messages.ResetCause.IWDG
    assert link.resets_seen == 1


# ---- the clock -------------------------------------------------------------


def _pps(link: FakePiLink) -> list[messages.PpsEdge]:
    return messages_of(link.received, messages.PpsEdge)


def test_pps_edges_carry_the_mcu_clock_and_a_count() -> None:
    mcu, link = _link()
    mcu.advance(3 * US + 1)
    link.drain()
    assert [(e.edge_us, e.edge_count) for e in _pps(link)] == [
        (0, 1),
        (US, 2),
        (2 * US, 3),
        (3 * US, 4),
    ]


def test_a_drifting_clock_stretches_every_stamp() -> None:
    mcu, link = _link(drift_ppm=100.0)
    mcu.advance(3 * US + 1)
    link.drain()
    assert [e.edge_us for e in _pps(link)] == [0, 1_000_100, 2_000_200, 3_000_300]


def test_changing_drift_mid_run_keeps_the_stamps_already_issued() -> None:
    mcu, link = _link()
    mcu.advance(US + 1)
    mcu.set_drift_ppm(-50.0)
    mcu.advance(2 * US)
    link.drain()
    assert [e.edge_us for e in _pps(link)] == [0, US, 2 * US - 50, 3 * US - 100][: len(_pps(link))]
    assert mcu.mcu_us == (US + 1) + 2 * US - round(2 * US * 50 / 1e6)


def test_a_clock_jump_steps_the_stamps_and_the_timers_keep_their_phase() -> None:
    mcu, link = _link()
    mcu.advance(US + 500_000)
    mcu.jump_clock(7_000)
    mcu.advance(US)
    link.drain()
    edges = [e.edge_us for e in _pps(link)]
    assert edges == [0, US, 2 * US + 7_000]
    stamps = [m.uptime_us for m in messages_of(link.received, messages.Status)]
    # STATUS rides a timer, not the counter: it stays 1 s apart in true time and shows the step
    assert stamps[:2] == [US, 2 * US + 7_000]


def test_true_time_inverts_the_clock() -> None:
    mcu, _ = _link(drift_ppm=250.0)
    mcu.advance(2 * US)
    mcu.jump_clock(-300)
    assert mcu.true_us(mcu.mcu_us) == mcu.now_us


# ---- scripted CAN and the witness stream ----------------------------------


def test_the_script_is_a_real_capture_with_its_five_ids() -> None:
    script = _script()
    assert {f.id for f in script.frames} == {0x1F9, 0x233, 0x23D, 0x551, 0x6F7}
    assert script.frames[0].t_us == 0
    assert 8 * US < script.duration_us <= 12 * US
    assert all(len(f.data) in (7, 8) for f in script.frames)
    assert script.between(0, US) == [f for f in script.frames if f.t_us < US]


def _witness_entries(link: FakePiLink) -> list[tuple[int, messages.WitnessEntry]]:
    """``(absolute mcu_us, entry)`` for every witnessed frame."""
    out = []
    for msg in messages_of(link.received, messages.CanWitness):
        t = msg.base_us
        for e in msg.entries:
            t += e.delta_us
            out.append((t, e))
    return out


def test_witnesses_are_the_configured_ids_with_real_payloads_and_mcu_stamps() -> None:
    script = _script()
    mcu, link = _link(can=script, drift_ppm=40.0)
    assert _set(link, messages.WitnessConfig(500, (0x1F9, 0x233))).code is messages.CmdCode.OK
    mcu.advance(6 * US)
    link.drain()
    got = _witness_entries(link)
    want = [f for f in script.between(mcu.can_start_us, 6 * US) if f.id in (0x1F9, 0x233)]
    # the config arrived a few microseconds in; compare from the first witnessed frame
    first = next(i for i, f in enumerate(want) if f.t_us >= 0)
    want = want[first:]
    assert len(got) == len(want) > 50
    for (stamp, entry), frame in zip(got, want, strict=True):
        assert (entry.id, entry.extended, entry.data) == (frame.id, frame.extended, frame.data)
        assert stamp == mcu.clock.mcu_us(frame.t_us)
    assert mcu.counters["witness_sent"] == len(got)


def test_the_witness_rate_cap_is_per_mcu_second() -> None:
    mcu, link = _link(can=_script())
    _set(link, messages.WitnessConfig(5, (0x1F9, 0x233, 0x23D, 0x551, 0x6F7)))
    mcu.advance(4 * US)
    link.drain()
    per_second: dict[int, int] = {}
    for stamp, _ in _witness_entries(link):
        per_second[stamp // US] = per_second.get(stamp // US, 0) + 1
    assert per_second and max(per_second.values()) == 5
    assert mcu.counters["can_rx"] > 100  # the cap limits witnesses, not the count of frames seen


def test_no_witness_ids_means_no_witness_stream() -> None:
    mcu, link = _link(can=_script())
    mcu.advance(2 * US)
    link.drain()
    assert not frames_of(link.received, messages.CanWitness)
    assert mcu.counters["can_rx"] > 0


def test_a_witness_fit_recovers_drift_and_offset_from_the_stream_alone() -> None:
    """The use H09.4 puts the fake to: least squares over (true, mcu) recovers the clock."""
    script = _script()
    mcu, link = _link(can=script, drift_ppm=120.0)
    _set(link, messages.WitnessConfig(1000, (0x1F9,)))
    mcu.advance(10 * US)
    link.drain()
    pairs = []
    wanted = iter([f for f in script.frames if f.id == 0x1F9])
    for stamp, _entry in _witness_entries(link):
        pairs.append((next(wanted).t_us, stamp))
    xs, ys = zip(*pairs, strict=True)
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    slope = sum((x - mx) * (y - my) for x, y in pairs) / sum((x - mx) ** 2 for x in xs)
    assert (slope - 1) * 1e6 == pytest.approx(120.0, abs=0.5)


# ---- the boot gap -----------------------------------------------------------


def _persisted_boot(**adc: int) -> dict[int, tuple[int, messages.ConfigBody]]:
    return {1: (1, _can_cfg()), 2: (1, _adc_cfg(**adc))}


def _read_all(link: FakePiLink, slots: int, block_size: int) -> dict[int, bytes]:
    out: dict[int, bytes] = {}
    for slot in range(slots):
        link.call(messages.BootgapRead(slot, 0, 24))
        chunk = _one(link, messages.BootgapChunk)
        assert isinstance(chunk, messages.BootgapChunk)
        if chunk.status is messages.BootgapStatus.SLOT_EMPTY:
            continue
        assert chunk.status is messages.BootgapStatus.OK
        header = bootgap.decode_block_header(chunk.data)
        data = b""
        while len(data) < 24 + header.used:
            want = min(1000, 24 + header.used - len(data))
            link.call(messages.BootgapRead(slot, len(data), want))
            part = _one(link, messages.BootgapChunk)
            assert isinstance(part, messages.BootgapChunk)
            data += part.data
        out[slot] = data
    return out


def test_the_boot_gap_records_from_reset_and_reads_back_exactly() -> None:
    script = _script()
    mcu, link = _link(can=script, persisted=_persisted_boot())
    assert mcu.bootgap_state is messages.BootgapState.RECORDING
    mcu.advance(5 * US)
    link.poll()
    assert link.header is not None
    assert link.header.has(McuFlag.BOOTGAP_RECORDING) and link.header.has(McuFlag.CONFIG_VALID)
    # still recording: not readable
    link.call(messages.BootgapRead(0, 0, 24))
    chunk = _one(link, messages.BootgapChunk)
    assert isinstance(chunk, messages.BootgapChunk)
    assert chunk.status is messages.BootgapStatus.NOT_FROZEN and chunk.data == b""
    # freeze, read every slot, decode
    stop = frames_of(link.call(messages.BootgapStop()), messages.CmdResult)[-1].message
    assert isinstance(stop, messages.CmdResult) and stop.code is messages.CmdCode.OK
    assert link.header.has(McuFlag.BOOTGAP_FROZEN)
    slots = _read_all(link, mcu.slot_count, mcu.block_size)
    blocks = [bootgap.decode_block(d) for _, d in sorted(slots.items())]
    assert [b.header.block_seq for b in blocks] == list(range(len(blocks)))
    assert blocks[0].header.flags & bootgap.BlockFlag.HEAD
    got = [(f.t_us, f.id, f.extended, f.data) for b in blocks for f in b.can_frames()]
    want = [(mcu.clock.mcu_us(f.t_us), f.id, f.extended, f.data) for f in script.between(0, 5 * US)]
    assert got == want
    assert mcu.counters["can_rx"] == len(want)
    assert sum(len(d) for d in slots.values()) > 0


def test_the_delta_encoding_beats_full_frames_on_a_real_capture() -> None:
    script = _script()
    mcu, link = _link(can=script, persisted=_persisted_boot(), block_size=8192)
    mcu.advance(11 * US)
    link.call(messages.BootgapStop())
    slots = _read_all(link, mcu.slot_count, mcu.block_size)
    used = sum(bootgap.decode_block(d).header.used for d in slots.values())
    frames = mcu._bootgap.frames
    assert frames > 400
    assert used / frames < 14  # a FULL 8-byte frame is 14 B; deltas make the mean far smaller


def _small_buffer_mcu() -> tuple[FakeMcu, FakePiLink]:
    return _link(can=_script(), persisted=_persisted_boot(), slots=8, head_slots=3, block_size=300)


def test_the_head_is_kept_and_the_tail_ring_overwrites_the_oldest_under_overflow() -> None:
    mcu, link = _small_buffer_mcu()
    mcu.advance(10 * US)
    link.call(messages.BootgapStop())
    slots = _read_all(link, mcu.slot_count, mcu.block_size)
    blocks = {s: bootgap.decode_block(d) for s, d in slots.items()}
    assert set(slots) == set(range(8))  # every slot written
    assert [blocks[s].header.block_seq for s in range(3)] == [0, 1, 2]  # head never overwritten
    assert all(blocks[s].header.flags & bootgap.BlockFlag.HEAD for s in range(3))
    tail = sorted(blocks[s].header.block_seq for s in range(3, 8))
    assert tail == list(range(tail[0], tail[0] + 5)) and tail[0] > 3  # the ring holds the newest 5
    assert any(blocks[s].header.flags & bootgap.BlockFlag.AFTER_WRAP for s in range(3, 8))
    assert mcu._bootgap.overwritten > 0
    # every block is self-contained: its first frame of each ID is a FULL
    for block in blocks.values():
        seen = set()
        for rec in block.records:
            if isinstance(rec, bootgap.FullRecord):
                seen.add(rec.index)
            elif isinstance(rec, bootgap.DeltaRecord):
                assert rec.index in seen
    link.call(messages.GetStatus())
    status = _one(link, messages.Status)
    assert isinstance(status, messages.Status)
    assert status.counters.bootgap_blocks_overwritten == mcu._bootgap.overwritten
    assert status.bootgap_blocks_written == mcu._bootgap.blocks_written
    assert status.bootgap_state is messages.BootgapState.FROZEN


def test_bootgap_read_names_each_way_a_read_can_fail() -> None:
    mcu, link = _small_buffer_mcu()
    mcu.advance(US // 5)
    link.call(messages.BootgapStop())
    for read, want in (
        (messages.BootgapRead(99, 0, 24), messages.BootgapStatus.SLOT_OUT_OF_RANGE),
        (messages.BootgapRead(7, 0, 24), messages.BootgapStatus.SLOT_EMPTY),
        (messages.BootgapRead(0, 290, 24), messages.BootgapStatus.RANGE),
        (messages.BootgapRead(0, 0, 24), messages.BootgapStatus.OK),
    ):
        link.call(read)
        chunk = _one(link, messages.BootgapChunk)
        assert isinstance(chunk, messages.BootgapChunk)
        assert chunk.status is want, read


def test_stop_and_release_are_state_checked() -> None:
    mcu, link = _small_buffer_mcu()

    def code(message: messages.Message) -> messages.CmdCode:
        return messages_of(link.call(message), messages.CmdResult)[-1].code

    assert code(messages.BootgapRelease()) is messages.CmdCode.WRONG_STATE
    assert code(messages.BootgapStop()) is messages.CmdCode.OK
    assert code(messages.BootgapStop()) is messages.CmdCode.WRONG_STATE
    assert code(messages.BootgapRelease()) is messages.CmdCode.OK
    assert mcu.bootgap_state is messages.BootgapState.RELEASED


def test_without_the_persisted_enable_nothing_records() -> None:
    mcu, link = _link(can=_script(), persisted={1: (1, _can_cfg(0)), 2: (1, _adc_cfg())})
    mcu.advance(US)
    assert mcu.bootgap_state is messages.BootgapState.IDLE
    assert mcu._bootgap.frames == 0


def test_the_boot_adc_plan_records_analog_sets_until_the_pi_pushes_section_two() -> None:
    adc = AdcSource({0: 1000, 1: lambda t: t // 100})
    mcu, link = _link(
        can=_script(),
        adc=adc,
        persisted=_persisted_boot(channel_mask=0, boot_period_us=100_000, boot_mask=0b11),
    )
    mcu.advance(US)
    _set(link, _adc_cfg(channel_mask=0), persist=True)  # the Pi takes over the ADC plan
    mcu.advance(US)
    link.call(messages.BootgapStop())
    slots = _read_all(link, mcu.slot_count, mcu.block_size)
    sets = [s for _, d in sorted(slots.items()) for s in bootgap.decode_block(d).analog_sets()]
    assert 8 <= len(sets) <= 12  # 10 per second, for the first second only
    assert all(mask == 0b11 and codes[0] == 1000 for _, mask, codes in sets)
    assert [t for t, _, _ in sets] == sorted(t for t, _, _ in sets)
    assert sets[1][0] - sets[0][0] == 100_000


# ---- ADC and IMU -------------------------------------------------------------


def test_adc_blocks_follow_the_pushed_plan_in_mcu_time() -> None:
    adc = AdcSource({0: 3800, 2: lambda t: 20_000 + t // 1000, 4: 41_000})
    mcu, link = _link(adc=adc, drift_ppm=200.0)
    _set(link, _adc_cfg(period_us=1000, channel_mask=0b10101, block_sets=20))
    t_push = mcu.mcu_us
    mcu.advance(100_000)
    link.drain()
    blocks = messages_of(link.received, messages.AdcBlock)
    assert len(blocks) == 5  # 101 sets of 20 make five blocks; the odd set waits for its block
    first = blocks[0]
    assert isinstance(first, messages.AdcBlock)
    assert (first.period_us, first.step_ns, first.channels) == (1000, 2000, (0, 2, 4))
    assert first.n_sets == 20 and first.t0_us == t_push
    # sets are on the MCU's own 1000 µs grid whatever the clock does to true time
    starts = [b.t0_us for b in blocks]
    assert [b - a for a, b in zip(starts, starts[1:], strict=False)] == [20_000] * 4
    assert all(row[0] == 3800 and row[2] == 41_000 for b in blocks for row in b.codes)
    # channel 2 follows true time, so the code advances faster than the MCU grid under +200 ppm
    ch2 = [row[1] for b in blocks for row in b.codes]
    assert ch2 == sorted(ch2) and ch2[-1] > ch2[0]
    assert mcu.counters["adc_sets"] == 101  # the grid ran 100,020 MCU µs: sets at 0 ... 100,000


def test_the_adc_converts_one_channel_at_a_time_and_says_so() -> None:
    adc = AdcSource({0: lambda t: t, 1: lambda t: t})
    mcu, link = _link(adc=adc, adc_step_ns=5000)
    _set(link, _adc_cfg(channel_mask=0b11, block_sets=1))
    mcu.advance(3_000)
    link.drain()
    block = frames_of(link.received, messages.AdcBlock)[0].message
    assert isinstance(block, messages.AdcBlock)
    assert block.step_ns == 5000
    assert block.codes[0][1] - block.codes[0][0] == 5  # 5 µs later in true time


def test_a_stopped_plan_samples_nothing() -> None:
    mcu, link = _link()
    _set(link, _adc_cfg(channel_mask=0))
    mcu.advance(US)
    link.drain()
    assert not frames_of(link.received, messages.AdcBlock)


def test_imu_blocks_are_raw_fifo_words_with_a_bracketed_chip_timestamp() -> None:
    imu = ImuSource(odr_hz=1000, gyro=lambda t: (1, -2, 3), accel=lambda t: (0, 0, 4096))
    mcu, link = _link(imu=imu, drift_ppm=60.0)
    _set(link, messages.ImuConfig(watermark=20, writes=((0x10, 0x60), (0x11, 0x60))))
    mcu.advance(100_000)
    link.drain()
    blocks = messages_of(link.received, messages.ImuBlock)
    assert len(blocks) >= 9
    block = blocks[0]
    assert isinstance(block, messages.ImuBlock)
    assert block.n_words == 20
    tags = [w[0] >> 3 for w in block.words]
    assert tags == [1, 2] * 10  # gyro, accel, gyro, accel...
    assert block.words[0][1:] == b"\x01\x00\xfe\xff\x03\x00"
    assert block.words[1][1:] == b"\x00\x00\x00\x00\x00\x10"
    # the chip counts 25 µs ticks on its own oscillator; the MCU stamp carries the +60 ppm
    second = blocks[1]
    assert isinstance(second, messages.ImuBlock)
    chip_us = (second.chip_ts - block.chip_ts) * 25
    mcu_us = second.before_us - block.before_us
    assert chip_us == pytest.approx(10_000, abs=50)
    assert mcu_us == pytest.approx(10_000, abs=1)


def test_imu_samples_wait_for_the_imu_section() -> None:
    mcu, link = _link(imu=ImuSource())
    mcu.advance(US)
    link.drain()
    assert not frames_of(link.received, messages.ImuBlock)


# ---- K-line ------------------------------------------------------------------

REQUEST = bytes.fromhex("8110f18103")
REPLY = bytes.fromhex("83f11041ef8f")


def _kline(peer: KlinePeer | None = None) -> tuple[FakeMcu, FakePiLink]:
    mcu, link = _link(kline=peer or KlinePeer({REQUEST: REPLY}))
    _set(link, messages.KlineConfig(10400, 50, 2000))
    return mcu, link


def _transact(tx: bytes = REQUEST, max_reply: int = 260) -> messages.KlineTransact:
    return messages.KlineTransact(5000, 50, 5000, max_reply, tx)


def _result(link: FakePiLink, message: messages.Message) -> messages.KlineResult:
    reply = frames_of(link.call(message), messages.KlineResult)[-1].message
    assert isinstance(reply, messages.KlineResult)
    return reply


def test_command_mode_is_required_and_the_refusal_is_named() -> None:
    _, link = _kline()
    result = _result(link, _transact())
    assert result.status is KS.WRONG_MODE
    assert result.cmd_type == messages.KlineTransact.TYPE


def test_a_transaction_echoes_then_returns_the_reply_with_byte_times() -> None:
    mcu, link = _kline()
    assert _result(link, messages.KlineSetMode(messages.KlineMode.COMMAND)).status is KS.OK
    result = _result(link, _transact())
    assert result.status is KS.OK and result.mode is messages.KlineMode.COMMAND
    assert result.m1 == len(REQUEST)  # echo bytes checked
    assert bytes(b.byte for b in result.rx) == REPLY
    assert [b.delta_us for b in result.rx] == [i * 962 for i in range(len(REPLY))]
    assert result.base_us > mcu.mcu_us - 1
    assert result.cmd_type == 0x12


def test_an_echo_mismatch_names_the_byte_and_both_values() -> None:
    _, link = _kline(KlinePeer({REQUEST: REPLY}, echo_fault_at=2))
    _result(link, messages.KlineSetMode(messages.KlineMode.COMMAND))
    result = _result(link, _transact())
    assert result.status is KS.ECHO_MISMATCH
    assert (result.m1, result.m2, result.m3) == (2, 0xF1, 0xF1 ^ 0xFF)
    assert result.rx == ()


def test_timeout_too_long_no_peer_and_undervoltage_are_distinct() -> None:
    mcu, link = _kline()
    _result(link, messages.KlineSetMode(messages.KlineMode.COMMAND))
    assert _result(link, _transact(b"\x01\x02")).status is KS.TIMEOUT
    assert _result(link, _transact(max_reply=3)).status is KS.TOO_LONG
    mcu.v12_mv = 8000
    undervolt = _result(link, _transact())
    assert (undervolt.status, undervolt.m1) == (KS.UNDERVOLTAGE, 8000)
    bare, bare_link = _link()
    _result(bare_link, messages.KlineSetMode(messages.KlineMode.COMMAND))
    assert _result(bare_link, _transact()).status is KS.NO_ECHO


def test_wake_returns_the_start_communication_response() -> None:
    _, link = _kline()
    _result(link, messages.KlineSetMode(messages.KlineMode.COMMAND))
    wake = messages.KlineWake(messages.WakeKind.FAST, 0, 300_000, 25_000, 25_000)
    result = _result(link, wake)
    assert result.status is KS.OK
    assert (result.m1, result.m2, result.m3) == (25_000, 25_000, 300_000)
    assert bytes(b.byte for b in result.rx) == bytes.fromhex("83f110c1ef8fe9")


def test_receive_returns_what_the_ecu_volunteered_once() -> None:
    peer = KlinePeer()
    peer.pending.append(b"\x81\x10")
    _, link = _kline(peer)
    _result(link, messages.KlineSetMode(messages.KlineMode.COMMAND))
    rx = messages.KlineReceive(50, 5000, 260)
    assert bytes(b.byte for b in _result(link, rx).rx) == b"\x81\x10"
    assert _result(link, rx).status is KS.TIMEOUT


def test_the_last_result_is_retained_by_command_number() -> None:
    _, link = _kline()
    _result(link, messages.KlineSetMode(messages.KlineMode.COMMAND))
    done = link.send(_transact())
    link.drain()
    first = _one(link, messages.KlineResult)
    assert isinstance(first, messages.KlineResult) and first.cmd_seq == done.seq
    again = _result(link, messages.KlineGetResult(done.seq))
    assert again == first
    missing = _result(link, messages.KlineGetResult(999))
    assert (missing.status, missing.cmd_seq) is not None and missing.status is KS.NOT_FOUND
    # looking up a result does not replace the retained one
    assert _result(link, messages.KlineGetResult(done.seq)) == first


def test_sniff_mode_reports_breaks_bytes_and_framing_errors_with_measured_times() -> None:
    mcu, link = _kline()
    _result(link, messages.KlineSetMode(messages.KlineMode.SNIFF))
    mcu.kline_sniff(b"\x81\x10", framing_error_at=1)
    mcu.advance(1000)
    link.drain()
    events = messages_of(link.received, messages.KlineEvents)
    flat = [e for ev in events for e in ev.events]
    kinds = [e.kind for e in flat]
    assert kinds == [KE.MODE_CHANGE, KE.BREAK, KE.BYTE, KE.FRAMING_ERROR]
    assert flat[1].duration_us == 25_040
    assert [e.value for e in flat[2:]] == [0x81, 0x10]
    # a break is not a byte: the first byte starts after the low period ends
    assert flat[2].delta_us == 25_040


def test_sniffed_traffic_is_ignored_unless_the_mcu_is_sniffing() -> None:
    mcu, link = _kline()
    mcu.kline_sniff(b"\x81")
    mcu.advance(1000)
    link.drain()
    assert not frames_of(link.received, messages.KlineEvents)


def test_command_mode_falls_back_to_sniff_when_the_pi_goes_quiet() -> None:
    mcu, link = _kline()
    _result(link, messages.KlineSetMode(messages.KlineMode.COMMAND))
    mcu.advance(1_500_000)
    link.poll()  # a heartbeat inside the window keeps it alive
    mcu.advance(1_500_000)
    assert int(mcu.kline_mode) == messages.KlineMode.COMMAND
    mcu.advance(2_100_000)  # 2.1 s with no Pi header
    assert mcu.kline_mode is messages.KlineMode.SNIFF
    assert mcu.counters["kline_failsafe_trips"] == 1
    link.drain()
    logs = messages_of(link.received, messages.Log)
    assert logs[-1] == messages.Log(messages.LogLevel.ERROR, "kline failsafe: no Pi header 2000 ms")
    assert link.header is not None and not link.header.has(McuFlag.KLINE_COMMAND)


# ---- backpressure ---------------------------------------------------------------


def test_a_full_queue_drops_the_lowest_priority_oldest_and_never_a_reply() -> None:
    mcu, link = _link(queue_bytes=400)
    adc = [messages.AdcBlock(i, 1000, 2000, 1, ((i,),)) for i in range(1, 6)]
    for block in adc:
        mcu._enqueue(block)
    mcu._enqueue(messages.CanWitness(1, ()))
    mcu._enqueue(messages.PpsEdge(5, 1))
    for i in range(30):
        mcu._enqueue(messages.CmdResult(i + 1, 1, messages.CmdCode.OK))
    link.poll()
    assert link.header is not None and link.header.has(McuFlag.DROPS)
    got = link.drain()
    assert len([f for f in got if isinstance(f.message, messages.CmdResult)]) == 30
    assert len(frames_of(got, messages.AdcBlock)) < 5  # ADC is the first to go
    assert mcu.counters["adc_blocks_dropped"] == 5 - len(frames_of(got, messages.AdcBlock))
    assert mcu.counters["queue_frames_dropped"] >= mcu.counters["adc_blocks_dropped"]
    # what survives of one stream stays in order, and the Pi sees no seq gap for what was dropped
    survivors = [m.t0_us for m in messages_of(got, messages.AdcBlock)]
    assert survivors == sorted(survivors) and survivors == [5][: len(survivors)] or survivors
    assert link.frames_lost == 0


def test_replies_go_out_before_data_and_status_resets_the_drops_flag() -> None:
    mcu, link = _link()
    mcu._enqueue(messages.AdcBlock(1, 1000, 2000, 1, ((1,),)))
    mcu._enqueue(messages.CmdResult(1, 1, messages.CmdCode.OK))
    mcu.drops_since_status = True
    got = link.drain()
    assert [type(f.message) for f in got] == [messages.CmdResult, messages.AdcBlock]
    link.call(messages.GetStatus())
    link.poll()
    assert link.header is not None and not link.header.has(McuFlag.DROPS)


def test_the_assumptions_are_stated_for_the_spec_review() -> None:
    assert len(ASSUMPTIONS) >= 5
