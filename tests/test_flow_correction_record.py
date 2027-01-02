"""What CANary reads back of receiver version 3's pressure correction, and how the lean
limit counts it (W12.F8)."""

from __future__ import annotations

import dataclasses
import struct

import pytest

from src.analysis import ram_tables as rt
from src.analysis.flow_correction import ONE, STATE_SIZE, WHOLE_GAIN, read_state
from src.decode.dids import (
    apply_memory_scaling,
    channels_of_other_programs,
    decode_memory_window,
    memory_channels,
    plan_memory_reads,
)
from src.paths import DATA_DIR
from src.yaml_load import load_yaml
from tests.flow_builders import FLOW, GAIN_AT, LAYOUT3, V3, base_image3, patched3

CHANNELS = {c.name: c for c in memory_channels() if c.name.startswith("ECM_FLOW_")}
OUR_ID = V3.calibration.calibration_id.value
TRUCK_ID = "1ZS44ACAN01"
WORDS = (0, 2, 9830, 34351, 34300, 32817, 32768, 4377, 4377, 500, 0, 1177, 3, 4, 5, 6, 187, 0)
STATE = struct.pack(">18H3I", *WORDS, 1, 2, 3)

# --- the record ------------------------------------------------------------------------


def test_the_channels_are_one_read_of_the_codes_own_state() -> None:
    (read,) = plan_memory_reads(list(CHANNELS.values()))
    assert read.address == FLOW.state
    assert read.length <= min(STATE_SIZE, 63)
    assert len(CHANNELS) == 10


def test_each_channel_decodes_to_what_read_state_says() -> None:
    (read,) = plan_memory_reads(list(CHANNELS.values()))
    reply = STATE[: read.length]
    got = {}
    for channel, offset in zip(read.channels, read.offsets, strict=True):
        raw = decode_memory_window(channel, reply, offset)
        assert raw is not None
        got[channel.name.removeprefix("ECM_FLOW_")] = (raw, apply_memory_scaling(channel, raw))
    state = read_state(STATE)
    assert state.ratio is not None
    assert state.shortfall is not None
    assert got["REASON"][0] == 0
    assert got["PRESSURE_RATIO"][1] == pytest.approx(
        state.ratio * FLOW.message.pressure_ratio.scale
    )
    for name, value in (
        ("SHORTFALL", state.shortfall),
        ("REFERENCE", state.reference),
        ("WOULD_APPLY", state.would),
        ("APPLIED", state.applied),
    ):
        assert got[name][1] == pytest.approx(value, abs=0.5 / ONE), name
    for name, count in (
        ("NISSAN", state.nissan),
        ("WORD", state.word),
        ("MESSAGES", state.taken),
        ("SILENCES", state.silences),
    ):
        assert got[name][0] == count, name


def test_no_reading_is_recorded_as_none_and_not_as_a_number() -> None:
    assert apply_memory_scaling(CHANNELS["ECM_FLOW_PRESSURE_RATIO"], 0xFFFF) is None
    assert apply_memory_scaling(CHANNELS["ECM_FLOW_SHORTFALL"], 0) is None


def test_only_an_ecm_with_the_correction_is_asked() -> None:
    ours = {name.upper() for name in CHANNELS}
    assert all(c.calibration_ids == [OUR_ID] for c in CHANNELS.values())
    assert ours <= channels_of_other_programs(TRUCK_ID)
    assert not ours & channels_of_other_programs(OUR_ID)


def test_the_tuning_capture_records_it_every_cycle() -> None:
    held = load_yaml((DATA_DIR / "nissan-xterra-2008" / "capture_profiles.yaml").read_text())
    tuning = next(p for p in held["profiles"] if p["name"] == "tuning")
    assert set(CHANNELS) <= set(tuning["memory"])
    assert {tuning["memory_rate_weights"][name] for name in CHANNELS} == {0.5}


# --- the lean limit --------------------------------------------------------------------

IMAGE = patched3(base_image3())
FLASHED = rt.flashed_table(IMAGE, LAYOUT3)
HELD = LAYOUT3.read_lean_inputs(lambda at, size: IMAGE[at : at + size])
SCALER_AT = next(p.offset for p in LAYOUT3.placed if p.table.id == "injector_flow_scaler")


def with_cells(*, gain: int = 0, scaler: int = 0) -> bytes:
    out = bytearray(FLASHED)
    struct.pack_into(">H", out, GAIN_AT, gain)
    (was,) = struct.unpack_from(">H", out, SCALER_AT)
    struct.pack_into(">H", out, SCALER_AT, was + scaler)
    return bytes(out)


def refusal(
    target: bytes, *, flashed: bytes = FLASHED, live: bytes | None = None
) -> rt.RamTableRefusalError | None:
    try:
        rt.plan_table_change(
            layout=LAYOUT3,
            flashed=flashed,
            live=flashed if live is None else live,
            target=target,
            lean_inputs=HELD,
        )
    except rt.RamTableRefusalError as exc:
        return exc
    return None


def test_no_reading_the_code_takes_can_lean_it_more_than_is_counted() -> None:
    allowed = FLOW.plausible
    for gain in (1, 64, 113, 256, WHOLE_GAIN):
        counted = FLOW.most_lean_percent(gain)
        assert counted <= FLOW.limit.less_percent
        worst = min(
            FLOW.multiplier(
                pressure_ratio=ratio,
                barometer=round(kpa * 512),
                factor=factor,
                rpm=rpm,
                load=load,
                gain=gain / WHOLE_GAIN,
            )
            for ratio in (allowed.pressure_ratio[0], 1.0, allowed.pressure_ratio[1])
            for kpa in allowed.barometer_kpa
            for factor in (allowed.min_factor, 255)
            for rpm in FLOW.reference.rpm
            for load in FLOW.reference.load
        )
        assert (1 - worst) * 100 <= counted + 1e-9
        # And it is no larger than it needs to be: that worst case is nearly reached.
        assert (1 - worst) * 100 >= 0.95 * counted


def test_a_gain_that_does_nothing_counts_as_nothing() -> None:
    assert FLOW.most_lean_percent(0) == 0
    assert FLOW.most_lean_percent(WHOLE_GAIN + 1) == 0  # the code takes it as none


def test_a_small_gain_passes_and_a_large_one_is_refused() -> None:
    most = LAYOUT3.lean.max_percent
    largest = max(g for g in range(WHOLE_GAIN + 1) if FLOW.most_lean_percent(g) <= most)
    assert refusal(with_cells(gain=largest)) is None
    refused = refusal(with_cells(gain=largest + 1))
    assert refused is not None
    assert refused.reason == "combined_lean"
    whole = refusal(with_cells(gain=WHOLE_GAIN))
    assert whole is not None
    assert "4.00 %" in whole.detail
    assert "gain" in whole.detail


def test_it_adds_up_with_the_other_tables() -> None:
    lean = -round(0.015 * struct.unpack_from(">H", FLASHED, SCALER_AT)[0])
    assert refusal(with_cells(scaler=lean)) is None
    assert refusal(with_cells(gain=64)) is None
    both = refusal(with_cells(gain=64, scaler=lean))
    assert both is not None
    assert both.reason == "combined_lean"


def test_a_smaller_gain_or_none_is_always_allowed() -> None:
    tuned = with_cells(gain=WHOLE_GAIN)
    assert refusal(FLASHED, live=tuned) is None
    # A tune flashed with a gain carries it: only more of it counts.
    assert refusal(with_cells(gain=512), flashed=tuned) is None


def test_a_program_without_it_is_limited_as_before() -> None:
    plain = dataclasses.replace(LAYOUT3, flow=None)
    assert (
        rt.combined_lean(
            layout=plain, flashed=FLASHED, target=with_cells(gain=WHOLE_GAIN), lean_inputs=HELD
        )
        is None
    )
