"""The flow correction of receiver version 3, run as compiled (W12.F8 step 2).

Every test runs ``firmware/ecm-ram-tables/v3/receiver.bin`` in the SH-2 interpreter. Most use
a made-up image and a stand-in for Nissan's routine; the last group runs Nissan's own
under it and skips where the operator's ROMs are absent.
"""

from __future__ import annotations

import dataclasses
import itertools
import math
import random
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pandas as pd
import pytest
from pydantic import ValidationError

from src.analysis.canary_program import (
    BOOT,
    CanaryProgram,
    ProgramBuildError,
    as_factory_tune,
    build_image,
    factory_program,
    with_current_receiver,
    with_receiver,
)
from src.analysis.ecm_receiver import ReceiverError
from src.analysis.flow_correction import FlowCorrection, read_state
from src.vehicle.measurement_feed import FeedReader
from tests.flow_builders import (
    CODE3,
    CONFIG3,
    CYCLE,
    FLOW,
    GAIN,
    GAIN_AT,
    OURS,
    R3,
    RECIPE_PATH,
    SOURCE3,
    STACK,
    V3,
    FlowEcm,
    base_image3,
    message,
    patched3,
)
from tests.receiver_builders import (
    BEGIN,
    CODE,
    LIMITS,
    OUT_OF_RANGE,
    RECIPE,
    ROM_MAP,
    Ecm,
    patched,
)
from tests.rom_fixtures import bench_conversion_tune, bench_ecu_image

#: 1.35 x 80.5 kPa: about 28 kPa of boost.
BOOST = round(1.35 * 8192)
FRAME = FLOW.message
IMAGE = patched3(base_image3())


@pytest.fixture
def ecm() -> FlowEcm:
    return FlowEcm(IMAGE)


@pytest.fixture
def full(ecm: FlowEcm) -> FlowEcm:
    ecm.set(gain=1024)
    return ecm


def in_python(ecm: FlowEcm, ratio: int, gain: float = 1.0) -> float:
    """The same sum in floating point, from what is in ``ecm``'s RAM."""
    words = FLOW.ecm
    return FLOW.multiplier(
        pressure_ratio=ratio / 8192,
        barometer=ecm.cpu.load(words.barometer, 2),
        factor=ecm.factor,
        rpm=ecm.cpu.load(words.rpm, 2) * words.rpm_per_count,
        load=ecm.cpu.load(words.load, 2),
        gain=gain,
    )


# --- the sum ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ratio", "barometer", "factor", "shortfall"),
    [
        # At ambient there is nothing to make up: sqrt(350 / 350) over a factor of 1.
        (1.0, 80.0, 255, 256 / 255),
        # Half an atmosphere under it, as Nissan's own factor for 40 kPa would be.
        (0.5, 80.0, 243, math.sqrt(350 / 390) * 256 / 243),
        # 40 kPa of boost, worked out by hand: sqrt(350 / 310) = 1.06256.
        (1.5, 80.0, 255, 1.06256 * 256 / 255),
    ],
)
def test_the_shortfall_is_the_injectors_flow_for_the_real_pressure(
    full: FlowEcm, ratio: float, barometer: float, factor: int, shortfall: float
) -> None:
    full.set(barometer=barometer)
    full.factor = factor
    full.run(round(ratio * 8192))
    assert full.state.shortfall == pytest.approx(shortfall, abs=2e-4)


STEP_1 = Path.home() / "canary-data" / "tmap-fuel-20270101" / "f8.pkl"


def test_it_finds_step_1s_shortfall_in_step_1s_reads(ecm: FlowEcm) -> None:
    """The known answer (data/analyses/2027-01-01-tmap-injector-flow.md): nothing at light
    load, 3 % just under ambient, a median of 5.5 % under boost and 7.9 at the most."""
    if not STEP_1.exists():
        pytest.skip("the reads of step 1 are not on this machine")
    reads = pd.read_pickle(STEP_1)  # noqa: S301 - the operator's own file
    reads = reads[(reads.cool >= 70) & (reads.boost > -15)].reset_index(drop=True)
    found = []
    ecm.run(BOOST)
    for k, read in enumerate(reads.itertuples()):
        barometer = int((read.baro + 0.5) * 512)
        a15 = min(255, (175 << 18) // ((175 << 10) + round(read.vac * 512)))
        ecm.factor = min(255, (a15 * 5259 + 0x128500) // 10000)
        ecm.set(rpm=read.rpm, load=int(read.bfs), barometer=barometer / 512)
        ecm.run(round(read.map / (barometer // 512) * 8192), calls=2, counter=14 + 3 * k)
        assert ecm.state.shortfall is not None
        # Nissan's factor without its two roundings down, which step 1 left out.
        whole = math.sqrt(350 / (350 + read.vac))
        found.append((ecm.state.shortfall * ecm.factor / 256 / whole - 1) * 100)
    assert len(found) == 563
    reads["found"] = found
    assert (reads.found - reads.pred).abs().max() < 0.3
    assert abs((reads.found - reads.pred).median()) < 0.1
    boosted = reads[reads.boost > 0].found
    assert boosted.median() == pytest.approx(5.5, abs=0.3)
    assert boosted.max() == pytest.approx(7.9, abs=0.4)


def test_it_agrees_with_the_same_sum_in_python_everywhere(full: FlowEcm) -> None:
    full.nissan = 60_000  # so a rounding of the word is small
    counter, worst, clamped, free = 0, 0.0, 0, 0
    full.run(BOOST)
    for rpm, load, ratio, barometer, factor in itertools.product(
        (1_000, 1_937.5, 5_587.5, 7_000),
        (0, 24_575, 24_576, 65_535),
        (0.11, 0.6, 1.02, 1.27, 1.52, 1.99),
        (50.3, 80.9, 101.3),
        (225, 244, 255),
    ):
        full.set(rpm=rpm, load=load, barometer=barometer)
        full.factor = factor
        raw = round(ratio * 8192)
        # Two calls: Nissan's routine does its work in one of them.
        for _ in range(2):
            counter += 1
            full.hear(message(raw, 13 + counter))
            word = full.call()
        want = in_python(full, raw)
        worst = max(worst, abs(full.state.applied - want), abs(word / full.nissan - want))
        clamped += abs(want - 1) > 0.0399
        free += abs(want - 1) < 0.0399
    assert worst < 2e-4, worst
    assert min(clamped, free) > 90, "the grid has to reach both sides of the limit"


def test_the_reference_is_the_tables_between_and_past_its_nodes(ecm: FlowEcm) -> None:
    for rpm, load in itertools.product(range(1_000, 7_400, 263), range(0, 65_536, 4_001)):
        ecm.set(rpm=rpm, load=load)
        ecm.call()
        ecm.call()
        counts = ecm.cpu.load(FLOW.ecm.rpm, 2) * FLOW.ecm.rpm_per_count
        assert ecm.state.reference == pytest.approx(FLOW.reference.at(counts, load), abs=1e-4), (
            rpm,
            load,
        )


def test_a_changed_byte_of_its_numbers_is_noticed() -> None:
    """That the comparisons above can fail: one byte of the reference, and one of the code."""
    at = FLOW.config + len(FLOW.block(0)) - 1  # the last node, low byte
    for where in (at - 1, CYCLE - CODE3.base + R3.code - 0x40):
        image = bytearray(IMAGE)
        image[where] ^= 0x08
        ecm = FlowEcm(bytes(image))
        ecm.set(gain=1024, rpm=5_600, load=49_152)
        try:
            ecm.run(BOOST)
            wrong = abs(ecm.state.applied - in_python(ecm, BOOST)) > 2e-4
        except (ValueError, RuntimeError, NotImplementedError, AssertionError):
            wrong = True
        assert wrong, hex(where)


# --- how far it may go -------------------------------------------------------------------


def test_the_word_stays_inside_the_limit(full: FlowEcm) -> None:
    low, high = FLOW.limit.less_percent / 100, FLOW.limit.more_percent / 100
    full.factor = 225
    assert full.run(round(1.9 * 8192)) == round(full.nissan * (1 + high))
    full.factor = 255
    assert full.run(round(0.2 * 8192), counter=100) == round(full.nissan * (1 - low))


def test_the_word_cannot_wrap(full: FlowEcm) -> None:
    full.nissan, full.factor = 65_000, 225
    assert full.run(round(1.9 * 8192)) == 65_535


def test_a_gain_of_nothing_is_nissans_word_bit_for_bit(ecm: FlowEcm) -> None:
    rng = random.Random(5)  # noqa: S311
    for k in range(300):
        ecm.nissan, ecm.factor = rng.randrange(65_536), rng.randrange(225, 256)
        ecm.hear(message(rng.randrange(6_000, 14_000), k))
        assert ecm.call() in (ecm.nissan, ecm.state.nissan)
        assert ecm.state.word == ecm.state.nissan
    state = ecm.state
    assert (state.corrected, state.applied, state.hearing) == (0, 1.0, "listening")
    assert state.reason == "free"
    # And what it would have done is there to be read.
    ecm.nissan, ecm.factor = 4_200, 240
    ecm.run(BOOST, counter=70)
    assert ecm.state.would == pytest.approx(in_python(ecm, BOOST), abs=1e-4)
    assert ecm.state.would > 1.01


@pytest.mark.parametrize("gain", [1, 256, 512, 1023])
def test_part_of_a_gain_is_part_of_the_correction(full: FlowEcm, gain: int) -> None:
    full.set(gain=gain)
    full.factor = 248
    full.run(BOOST)
    assert full.state.applied == pytest.approx(in_python(full, BOOST, gain / 1024), abs=1e-4)


@pytest.mark.parametrize("gain", [1025, 0x8000, 0xFFFF])
def test_a_gain_that_is_not_one_corrects_nothing(full: FlowEcm, gain: int) -> None:
    full.set(gain=gain)
    assert full.run(BOOST) == full.nissan
    assert (full.state.reason, full.state.corrected) == ("gain_invalid", 0)


@pytest.mark.parametrize(
    ("rpm", "barometer", "factor", "reason"),
    [
        (200, 80, 240, "engine_slow"),
        (987.5, 80, 240, "engine_slow"),
        (3_000, 49.9, 240, "barometer_implausible"),
        (3_000, 110.1, 240, "barometer_implausible"),
        (3_000, 0, 240, "barometer_implausible"),
        (3_000, 80, 191, "factor_implausible"),
        (3_000, 80, 0, "factor_implausible"),
    ],
)
def test_nothing_is_corrected_when_the_rest_makes_no_sense(
    full: FlowEcm, rpm: float, barometer: float, factor: int, reason: str
) -> None:
    full.set(rpm=rpm, barometer=barometer)
    full.factor = factor
    assert full.run(BOOST) == full.nissan
    assert (full.state.reason, full.state.corrected) == (reason, 0)
    full.set(rpm=1_000, barometer=80)
    full.factor = 240
    assert full.run(BOOST, counter=50) > full.nissan, "and it does when it does"


def test_the_cycles_nissans_routine_skips_are_left_alone(full: FlowEcm) -> None:
    """Otherwise the correction is multiplied in again every other cycle."""
    full.run(BOOST)
    corrected, seen = full.cpu.load(FLOW.ecm.word, 2), set()
    assert corrected != full.nissan
    for k in range(40):
        full.hear(message(BOOST, 14 + k))
        before = full.state.runs
        seen.add((full.call(), full.state.runs - before))
    assert seen == {(corrected, 0), (corrected, 1)}
    assert full.next_called == 53


# --- the message -----------------------------------------------------------------------


def test_with_no_canary_from_key_on_it_is_nissans_ecm(full: FlowEcm) -> None:
    """Twenty seconds, and by then nothing in its state moves but a count: so it stays."""
    states = []
    for k in range(2_000):
        assert full.call() in (0, full.nissan)
        assert full.age <= 1, "an age past 199 sets a trouble code"
        if k in (1_001, 1_999):
            states.append(dataclasses.replace(full.state, runs=0))
    assert states[0] == states[1]
    assert (states[0].reason, states[0].hearing, states[0].ratio) == ("no_message", "silent", None)
    assert (states[0].bad_checksum, states[0].corrected) == (0, 0)


def test_when_the_messages_stop_the_word_is_nissans_in_40_ms(full: FlowEcm) -> None:
    assert full.run(BOOST) != full.nissan
    words = [full.call() for _ in range(300)]
    assert set(words[5:]) == {full.nissan}
    assert full.state.ratio is None
    assert full.age <= 1


def test_the_same_message_over_and_over_is_silence(full: FlowEcm) -> None:
    full.run(BOOST)
    stuck = message(round(1.2 * 8192), 200)
    words = []
    for _ in range(50):
        full.hear(stuck)
        words.append(full.call())
    assert set(words[7:]) == {full.nissan}


def test_old_messages_after_a_silence_are_not_used(full: FlowEcm) -> None:
    """Two that no module acknowledged, hours old and still `measured`, then new ones."""
    full.run(BOOST)
    for _ in range(100):
        full.call()
    full.hear(message(round(1.9 * 8192), 77))
    full.call()
    full.hear(message(round(1.9 * 8192), 78))
    for _ in range(3):
        assert full.call() == full.nissan
    used = []
    for k in range(10):
        full.hear(message(BOOST, 150 + k))
        full.call()
        used.append(full.state.ratio)
    assert set(used) == {None, BOOST}
    assert used.index(BOOST) >= 3


def test_a_gap_the_clock_does_not_show_is_still_a_silence(full: FlowEcm) -> None:
    """This looks every 10 ms, so 40 ms without a message can seem like 20. The counter tells."""
    full.run(BOOST)
    full.hear(message(BOOST, 15))
    full.call()
    full.hear(message(BOOST + 1, 17))  # one lost: no silence
    full.call(ticks=20)
    assert full.state.ratio == BOOST + 1
    full.hear(message(BOOST + 2, 20))  # two lost
    full.call(ticks=20)
    assert (full.state.ratio, full.state.hearing) == (BOOST + 1, "waiting")


def test_an_interrupt_sees_nissans_store_and_ours_as_one(
    full: FlowEcm, monkeypatch: pytest.MonkeyPatch
) -> None:
    full.run(BOOST)
    held: list[tuple[int, int, int]] = []
    cpu, store = full.cpu, full.cpu.store

    def watched(address: int, size: int, value: int) -> None:
        if address == FLOW.ecm.word:
            held.append((cpu.sr, cpu.masked, value))
        store(address, size, value)

    monkeypatch.setattr(cpu, "store", watched)
    for k in range(2):
        full.hear(message(BOOST, 14 + k))
        full.call()
    (sr, first, nissans), (sr_after, second, ours) = held
    assert (sr, sr_after, nissans) == (0xF0, 0xF0, full.nissan)
    assert ours == full.state.word != nissans
    assert second > first, "and nothing let an interrupt in between"


def test_half_a_message_is_not_one(full: FlowEcm) -> None:
    for k in range(60):
        old, new = message(BOOST, k), message(round(0.8 * 8192) + k, k + 1)
        cut = 1 + k % 6
        if old[:cut] != new[:cut]:
            full.hear(new[:cut] + old[cut:])
        full.call()
        assert full.state.ratio is None
    assert full.state.taken == 0
    assert full.state.bad_checksum > 30


def test_every_wrong_checksum_is_refused(full: FlowEcm) -> None:
    for spoil in range(1, 256):
        full.hear(message(BOOST, spoil, spoil=spoil))
        full.call()
    assert (full.state.taken, full.state.bad_checksum) == (0, 255)
    assert full.cpu.load(FLOW.ecm.word, 2) == full.nissan


@pytest.mark.parametrize("status", [0, 2, 3, 4, 5, 0x81, 0xFF])
def test_only_measured_is_used(full: FlowEcm, status: int) -> None:
    for k in range(20):
        full.hear(message(BOOST, k, status=status))
        assert full.call() in (0, full.nissan)
    assert full.state.taken == 0
    # One in the middle of good ones takes back the reading before it, at once.
    full.run(BOOST, counter=40)
    if status == 0:
        return  # not a status at all: the same as nothing
    full.hear(message(BOOST, 54, status=status))
    full.call()
    assert full.state.ratio is None


def test_synthetic_never_corrects(full: FlowEcm) -> None:
    for k in range(200):
        full.hear(message(BOOST, k, status=FRAME.status.synthetic))
        assert full.call() in (0, full.nissan)
    assert full.state.corrected == 0


@pytest.mark.parametrize("ratio", [0, 818, 16_385, 0x7FFF, 0xFFFE, 0xFFFF])
def test_a_pressure_that_cannot_be_is_refused(full: FlowEcm, ratio: int) -> None:
    assert full.run(ratio) == full.nissan
    assert full.state.taken == 0
    assert full.state.out_of_range > 0
    for end in (819, 16_384):
        full.run(end, counter=60)
        assert full.state.ratio == end
        full.at += 1_000


def test_a_restart_starts_over(full: FlowEcm) -> None:
    for last in (None, message(round(1.9 * 8192), 99)):
        full.run(BOOST)
        if last is not None:
            full.hear(last)  # the controller's buffer outlives a restart
        full.start()
        full.set(gain=1024)
        state = full.state
        assert (state.reason, state.ratio, state.runs) == ("no_message", None, 0)
        for _ in range(20):
            assert full.call() in (full.nissan, state.word, full.cpu.load(FLOW.ecm.word, 2))
            assert full.state.ratio is None
        assert full.run(BOOST, counter=120) != full.nissan


def test_the_ecms_clock_may_start_again_or_wrap(full: FlowEcm) -> None:
    """The factory main loop can re-initialize itself, clock included, without a restart."""
    for clock in (3, 0xFFFFFFF0):
        full.run(BOOST)
        full.at = clock
        for k in range(8):
            full.call()
            if k >= 4:
                assert full.state.ratio is None
        full.run(BOOST, counter=100)
        assert full.state.ratio == BOOST
        if full.at > 1 << 32:
            full.at -= 1 << 32


def test_it_never_uses_what_canarys_own_reader_would_not() -> None:
    """Messages at real times, lost, silent and stale ones among them, through the ECM's 10 ms
    receive task, against ``FeedReader`` hearing each as it arrives."""
    used = 0
    for seed in range(6):
        rng = random.Random(seed)  # noqa: S311
        ecm, reader = FlowEcm(IMAGE), FeedReader(FRAME)
        accepted: set[int] = set()
        frames: list[tuple[float, int, bytes]] = []
        now, counter, serial = rng.uniform(0, 10), rng.randrange(256), 1_000
        while now < 3_000:
            chance = rng.random()
            serial += 1
            frames.append((now + rng.uniform(0, 2), serial, message(serial, counter)))
            if chance < 0.04:  # a silence, then up to two old frames back to back
                now += rng.uniform(30, 600)
                counter += rng.randrange(256)
                for _ in range(rng.randrange(3)):
                    serial, now = serial + 1, now + 0.3
                    frames.append((now, serial, message(serial, rng.randrange(256))))
                now += 2
            step = 1 if chance < 0.93 else 2  # one lost
            now, counter = now + 10 * step, counter + step
        for at, mark, data in frames:
            if reader.take(data, at / 1000) is not None:
                accepted.add(mark)
        poll, cycle, held = rng.uniform(0, 10), rng.uniform(0, 10), b""
        queue = iter(sorted(frames))
        following = next(queue, None)
        while cycle < 3_000:
            while poll <= cycle:
                while following is not None and following[0] <= poll:
                    held, following = following[2], next(queue, None)
                if held:
                    ecm.hear(held)
                poll += 10
            ecm.at = int(cycle / 1.024)
            ecm.call(ticks=0)
            ratio = ecm.state.ratio
            if ratio is not None:
                used += 1
                assert ratio in accepted, (seed, cycle)
            cycle += 10.24
    assert used > 500


# --- what it costs and what it touches -----------------------------------------------------


def test_no_cycle_takes_long() -> None:
    """Our part alone. For scale: one request of the receiver's takes up to 9,050, in the 1 ms
    task, and this runs in the main cycle, whose turn comes every 10 ms."""
    ecm = FlowEcm(IMAGE)
    ecm.set(gain=1024)
    rng, total, masked = random.Random(8), 0, 0  # noqa: S311
    for k in range(400):
        ecm.factor = rng.randrange(225, 256)
        ecm.set(
            rpm=rng.randrange(0, 7_000),
            load=rng.randrange(65_536),
            barometer=rng.uniform(50, 110),
        )
        ecm.hear(message(rng.randrange(819, 16_385), k // 2 if k < 20 else k))
        ecm.call()
        total, masked = max(total, ecm.cpu.executed), max(masked, ecm.cpu.longest)
    assert 1_000 < total < 1_600, total
    assert 150 < masked < 320, masked


def test_it_starts_up_with_the_receivers_own_start_up() -> None:
    """And the receiver is the one proven on the bench ECM, byte for byte."""
    assert CODE3.code[: len(CODE.code)] == CODE.code
    assert CODE3.service == CODE.service
    assert CODE3.start_up != CODE.start_up
    ecm = Ecm(IMAGE, CODE3)
    assert ecm.next_called == 1
    status = ecm.send(1)
    assert isinstance(status, bytes)
    assert int.from_bytes(status[5:7], "big") == 3
    assert ecm.live[GAIN_AT : GAIN_AT + 2] == b"\0\0"


def test_the_gain_is_changed_like_any_table() -> None:
    ecm = Ecm(IMAGE, CODE3)
    assert isinstance(ecm.send(BEGIN), bytes)
    assert isinstance(ecm.stage(GAIN_AT, (512).to_bytes(2, "big")), bytes)
    assert ecm.stage(GAIN_AT, (1_025).to_bytes(2, "big")) == OUT_OF_RANGE
    assert isinstance(ecm.use(), bytes)
    assert ecm.ram(GAIN, 2) == (512).to_bytes(2, "big")
    ecm.start()
    assert ecm.ram(GAIN, 2) == b"\0\0", "a restart always returns to the flashed gain"
    ecm.set(rpm=2_000, km_h=0)
    ecm.send(BEGIN)
    ecm.stage(GAIN_AT, (512).to_bytes(2, "big"))
    assert ecm.use() == 0x22, "and only on a parked vehicle"


def test_the_committed_binary_is_what_the_source_builds(tmp_path: Path) -> None:
    if shutil.which("sh-elf-gcc") is None:
        pytest.skip("no sh-elf-gcc on this machine")
    subprocess.run([str(SOURCE3 / "build.sh"), str(tmp_path)], check=True, timeout=60)  # noqa: S603
    for name in ("receiver.bin", "receiver.json"):
        assert (tmp_path / name).read_bytes() == (SOURCE3 / name).read_bytes(), name


# --- the recipe -------------------------------------------------------------------------


def _flow(**changed: object) -> FlowCorrection:
    return FlowCorrection.model_validate(FLOW.model_dump() | changed)


def test_a_recipe_that_would_not_work_is_refused() -> None:
    slot = FLOW.slot.model_dump()
    for index in (8, 9, 7):
        with pytest.raises(ValidationError, match=f"receive slot {index}"):
            _flow(slot=slot | {"index": index})
    moved = FRAME.model_dump()
    moved["counter"], moved["status"] = moved["status"] | {}, moved["status"] | {"byte": 5}
    with pytest.raises(ValidationError):
        _flow(message=moved)
    with pytest.raises(ValidationError, match="lost message"):
        _flow(timeout_ms=20)
    with pytest.raises(ValidationError, match="rpm nodes"):
        _flow(reference=FLOW.reference.model_dump() | {"rpm": [k * 700.0 for k in range(7)]})
    fields = V3.model_dump()
    fields["calibration"]["edits"] = [
        e for e in fields["calibration"]["edits"] if e["address"] != 0x964F
    ]
    with pytest.raises(ValidationError, match="do not put the pressure message in"):
        CanaryProgram.model_validate(fields)
    fields = V3.model_dump()
    fields["calibration"]["edits"][-1]["value"] = 4
    with pytest.raises(ValidationError, match="gain in flash"):
        CanaryProgram.model_validate(fields)
    fields = V3.model_dump()
    fields["receiver"]["flow"]["state"] = R3.staged + R3.size - 4
    with pytest.raises(ValidationError, match="overlap"):
        CanaryProgram.model_validate(fields)


def test_code_and_recipe_of_two_versions_do_not_mix() -> None:
    def put(spec: CanaryProgram, code: object) -> Callable[[], bytes]:
        return lambda: with_receiver(
            base_image3(),
            spec,
            ROM_MAP.checksums,
            limits=LIMITS,
            rom_map=ROM_MAP,
            code=code,  # type: ignore[arg-type]
        )

    for refused in (put(V3, CODE), put(RECIPE, CODE3)):
        with pytest.raises(ReceiverError) as error:
            refused()
        assert error.value.reason == "wrong_code"


def test_a_calibration_that_does_not_take_the_message_in_is_refused() -> None:
    image = bytearray(base_image3())
    at, _ = FLOW.slot_entry
    image[at : at + 4] = b"\x05\0\0\0"
    with pytest.raises(ReceiverError) as refused:
        patched3(bytes(image))
    assert refused.value.reason == "no_receive_slot"


def test_version_2_is_still_the_one_that_is_built_by_default() -> None:
    assert (RECIPE.receiver.version, RECIPE.receiver.flow) == (2, None)
    assert RECIPE.calibration.calibration_id.value != V3.calibration.calibration_id.value
    assert V3.receiver.size == RECIPE.receiver.size
    assert CONFIG3[:48] != b""
    assert V3.tables == RECIPE.tables
    assert RECIPE_PATH.name != "canary_program.yaml"


def test_a_state_that_is_not_one_is_refused() -> None:
    with pytest.raises(ValueError, match="not 48"):
        read_state(bytes(47))
    with pytest.raises(ValueError, match="not its state"):
        read_state(b"\xff" * 48)


# --- over Nissan's own program --------------------------------------------------------------

#: The barometer's raw word, charge temperature, rpm / 25, and the age counter's routine.
RAW_BAROMETER, CHARGE_TEMP, RPM_BYTE = 0xFFFF4C30, 0xFFFF2BD0, 0xFFFF11CF
COUNT_AGES = 0x0CB480
CHECKSUMS = ROM_MAP.checksums


@pytest.fixture(scope="module")
def real() -> tuple[bytes, bytes, bytes, bytes]:
    """The bench ECM's read, the truck's tune, and versions 2 and 3 made from them."""
    bench, truck = bench_ecu_image(), bench_conversion_tune()
    if bench is None or truck is None:
        pytest.skip("the operator's ROM images are not on this machine")
    two = patched(build_image(bench, truck, RECIPE, CHECKSUMS).image)
    return bench, truck, two, patched3(build_image(bench, truck, V3, CHECKSUMS).image)


#: What the routine waits for before it counts: the ignition, and its own time after it.
COUNTS_WHEN = {0xFFFF4792: 0x10, 0xFFFF4786: 0x80}


def running(image: bytes, *, ours: bool = True) -> FlowEcm:
    ecm = FlowEcm(image, real=True, start=ours)
    for at, bit in COUNTS_WHEN.items():
        ecm.cpu.store(at, 1, bit)
    for at in (0xFFFF4160 + 10 * k + j for k in range(30) for j in range(10)):
        ecm.cpu.store(at, 1, 0)
    return ecm


def without(image: bytes) -> FlowEcm:
    """An ECM with version 2, whose live tables are as the other's start-up leaves them."""
    ecm = running(image, ours=False)
    for table in RECIPE.receiver.tables:
        home = RECIPE.homes[table.id][0]
        for k in range(next(t.size for t in ROM_MAP.tables if t.id == table.id)):
            ecm.cpu.ram[RECIPE.receiver.live + table.offset + k] = image[home + k]
    return ecm


def drive(ecm: FlowEcm, rpm: int, load: int, raw: int, temp: int) -> None:
    ecm.set(rpm=rpm, load=load)
    ecm.cpu.store(RPM_BYTE, 1, rpm // 25)
    ecm.cpu.store(RAW_BAROMETER, 2, raw)
    ecm.cpu.store(CHARGE_TEMP, 1, temp)


POINTS = list(
    itertools.product(
        (1_200, 2_400, 4_000, 5_600), (6_000, 24_000, 47_000), (27_000, 30_000), (60,)
    )
)


def test_under_nissans_routine_it_is_nissans_word_until_it_has_a_gain(
    real: tuple[bytes, bytes, bytes, bytes],
) -> None:
    theirs, ours = without(real[2]), running(real[3])
    words = []
    for k, point in enumerate(POINTS * 2):
        for ecm in (theirs, ours):
            drive(ecm, *point)
        for j in range(2):
            ours.hear(message(BOOST, 2 * k + j))
            ours.call()
            theirs.cpu.r[15] = STACK.stop
            theirs.cpu.call(FLOW.hook.was)
        words.append(theirs.cpu.load(FLOW.ecm.word, 2))
        assert ours.cpu.load(FLOW.ecm.word, 2) == words[-1]
    assert len(set(words)) > 8, "the factory routine has to have worked these out"
    assert ours.state.hearing == "listening"


def test_over_nissans_routine_the_word_is_multiplied_once(
    real: tuple[bytes, bytes, bytes, bytes],
) -> None:
    ecm, total, masked = running(real[3]), 0, 0
    ecm.set(gain=1024)
    moved = set()
    for k, point in enumerate(POINTS):
        drive(ecm, *point)
        ratio = round((0.7 + 0.03 * (k % 24)) * 8192)
        for j in range(8):
            ecm.hear(message(ratio, 8 * k + j))
            ecm.call()
            total, masked = max(total, ecm.cpu.executed), max(masked, ecm.cpu.longest)
        state, factor = ecm.state, ecm.cpu.load(FLOW.ecm.factor, 1)
        assert factor >= 225
        scaler = ecm.cpu.load(R3.live + 0x42, 2)
        assert state.nissan == factor * scaler >> 8
        want = FLOW.multiplier(
            pressure_ratio=ratio / 8192,
            barometer=ecm.cpu.load(FLOW.ecm.barometer, 2),
            factor=factor,
            rpm=point[0],
            load=point[1],
        )
        assert ecm.cpu.load(FLOW.ecm.word, 2) == pytest.approx(state.nissan * want, abs=1.2)
        moved.add(ecm.cpu.load(FLOW.ecm.word, 2) - state.nissan)
    assert len(moved) > 10
    # Measured with Nissan's own routine in it: the whole cycle, and with interrupts held.
    assert (total < 2_200, masked < 1_000) == (True, True), (total, masked)


def test_the_slots_age_never_gets_to_where_a_code_is_set(
    real: tuple[bytes, bytes, bytes, bytes],
) -> None:
    """Nissan's own 10 ms count, with and without ours after it."""
    for image, kept in ((real[3], True), (real[3], False)):
        ecm = running(image)
        for _ in range(260):
            ecm.cpu.r[15] = STACK.stop
            ecm.cpu.call(COUNT_AGES)
            if kept:
                ecm.call()
                assert ecm.age <= 1
        assert (ecm.age > 199) != kept, "left alone it does get there"


def test_it_writes_nothing_else_over_nissans_routine(
    real: tuple[bytes, bytes, bytes, bytes],
) -> None:
    theirs, ours = without(real[2]), running(real[3])
    ours.set(gain=1024)
    for ecm in (theirs, ours):
        drive(ecm, *POINTS[3])
    for k in range(12):
        ours.hear(message(BOOST, k))
        ours.call()
        theirs.cpu.writes.clear()
        theirs.cpu.r[15] = STACK.stop
        theirs.cpu.call(FLOW.hook.was)
        nissans = {a for a, _ in theirs.cpu.writes}
        assert {a for a, _ in ours.cpu.writes if a not in STACK} <= nissans | OURS
    assert ours.state.corrected > 0


def test_version_3_differs_from_2_only_where_the_recipes_do(
    real: tuple[bytes, bytes, bytes, bytes],
) -> None:
    _, _, two, three = real
    listed = {at + k for at in V3.calibration.calibration_id.addresses for k in range(11)}
    listed |= {e.address for e in V3.calibration.edits}
    listed |= set(range(FLOW.hook.address, FLOW.hook.address + 4))
    listed |= set(range(R3.start_up_hook.address, R3.start_up_hook.address + 4))
    listed |= set(range(R3.config, 0x0E0000))
    own = CHECKSUMS.program
    assert own is not None
    words = (CHECKSUMS.sum_offset, CHECKSUMS.xor_offset, own.sum_offset, own.xor_offset)
    for word in words:
        listed |= set(range(word, word + 4))
    changed = {a for a in range(BOOT.stop, len(two)) if two[a] != three[a]}
    assert changed <= listed
    assert two[: BOOT.stop] == three[: BOOT.stop]


def test_a_tune_moves_between_the_versions(real: tuple[bytes, bytes, bytes, bytes]) -> None:
    bench, _, two, three = real

    def made(tune: bytes, spec: CanaryProgram, finish: Callable[[bytes], bytes]) -> bytes:
        return finish(build_image(bench, tune, spec, CHECKSUMS).image)

    edited = bytearray(two)
    edited[RECIPE.homes["fuel_targets"][0]] += 2
    edited_two = CHECKSUMS.write(bytes(edited)).rom
    moved = made(as_factory_tune(edited_two, RECIPE, CHECKSUMS), V3, patched3)
    at, entry = FLOW.slot_entry
    assert moved[at : at + 4] == entry
    assert [a for a in range(0x8000, 0x20000) if moved[a] != three[a]] == [
        a for a in range(0x8000, 0x20000) if edited_two[a] != two[a]
    ]
    # And back: the message goes too, or a program that never looks at it sets a code.
    back = made(as_factory_tune(moved, V3, CHECKSUMS), RECIPE, patched)
    assert back == edited_two
    with pytest.raises(ProgramBuildError) as refused:
        as_factory_tune(two, V3, CHECKSUMS)
    assert refused.value.reason == "wrong_calibration"


def test_version_3s_program_is_known_for_nissans_with_ours_in_it(
    real: tuple[bytes, bytes, bytes, bytes],
) -> None:
    bench, _, two, three = real
    for image, spec in ((two, RECIPE), (three, V3)):
        plain = factory_program(image, spec)
        assert plain[0x020000:0x0E0000] == bench[0x020000:0x0E0000]
    spoiled = bytearray(three)
    spoiled[0x053B90] ^= 1
    with pytest.raises(ProgramBuildError):
        factory_program(bytes(spoiled), V3)
    again = with_current_receiver(three, V3, CHECKSUMS, limits=LIMITS, rom_map=ROM_MAP, code=CODE3)
    assert again == three
