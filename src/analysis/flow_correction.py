"""Injector flow for the real manifold pressure: what receiver version 3 is told (W12.F8).

The code is ``firmware/ecm-ram-tables/v3/flow.c`` and its data is one block in flash, which
:meth:`FlowCorrection.block` writes. :meth:`FlowCorrection.multiplier` is the same sum in
floating point, for checking the compiled code against, and :func:`read_state` reads what it
leaves in RAM. The numbers are in ``canary_program_v3.yaml``; the physics and its known
answers are in ``data/analyses/2027-01-01-tmap-injector-flow.md``.

Pure: no file, no transport.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from typing import Annotated, Literal

import numpy as np
from pydantic import Field, model_validator

from src.strict_model import FrozenStrictModel
from src.vehicle.measurement_feed import FeedFrame, crc8_j1850

MAGIC = 0x464C4F57  # "FLOW"
#: 1.0 in the block and in the state.
ONE = 32768
#: The gain cell's count for a whole correction. Anything above it counts as none.
WHOLE_GAIN = 1024
#: The ECM's own pressure unit.
COUNTS_PER_KPA = 512
#: Built into flow.c: the distance between two nodes of the reference table.
RPM_COUNTS_PER_NODE = 64
LOAD_PER_NODE = 8192

_HEAD = struct.Struct(">13I")
_STATE = struct.Struct(">18H3I")
STATE_SIZE = _STATE.size
_NONE = 0xFFFF
_U16 = Annotated[int, Field(ge=0, le=0xFFFF)]


class Hook(FrozenStrictModel):
    """A program word that names a routine, and the one it names."""

    address: int
    was: int


class ReceiveSlot(FrozenStrictModel):
    """The entry of the ECM's table of CAN messages that ours goes in."""

    index: int = Field(ge=0)
    #: Entry ``i`` is four bytes at ``entries + 4i``: kind, length, id x 32.
    entries: int
    #: Slot ``i`` is ten bytes at ``ram + 10i``: status, age, then the data.
    ram: int
    #: Entries that are empty and still may not be used, and what reads them.
    reserved: dict[int, str]
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _free(self) -> ReceiveSlot:
        if self.index in self.reserved:
            raise ValueError(f"receive slot {self.index}: {self.reserved[self.index]}")
        return self


class EcmWords(FrozenStrictModel):
    """Where the factory program keeps what the sum needs."""

    flags: int
    skip_bit: int = Field(ge=0, le=7)
    word: int
    factor: int
    barometer: int
    load: int
    rpm: int
    rpm_per_count: float = Field(gt=0)
    tick: int
    tick_ms: float = Field(gt=0)
    rail_kpa: float = Field(gt=100, le=1000)


class Plausible(FrozenStrictModel):
    """Outside any of these the word is left as Nissan's."""

    min_rpm: float = Field(ge=500)
    barometer_kpa: tuple[float, float]
    #: The lowest of Nissan's pressure factor bytes its own sum can give.
    min_factor: int = Field(ge=128, le=255)
    pressure_ratio: tuple[float, float]
    why: str = Field(min_length=1)

    @model_validator(mode="after")
    def _in_order(self) -> Plausible:
        for low, high in (self.barometer_kpa, self.pressure_ratio):
            if not 0 < low < high:
                raise ValueError(f"{low} to {high} is not a range")
        # Past these the code's fixed-point sum would not fit.
        if self.pressure_ratio[1] > 2.5 or self.barometer_kpa[1] > 120:
            raise ValueError("a pressure ratio over 2.5 or a barometer over 120 kPa")
        return self


class CorrectionLimit(FrozenStrictModel):
    """The furthest from Nissan's word, whatever the gain and the message."""

    less_percent: float = Field(gt=0, le=10)
    more_percent: float = Field(gt=0, le=10)
    evidence: str = Field(min_length=1)


class ReferenceShortfall(FrozenStrictModel):
    """The shortfall the tune carries already, in percent, a row for each engine speed."""

    rpm: list[float] = Field(min_length=2)
    #: Base fuel schedule, counts.
    load: list[float] = Field(min_length=2)
    percent: list[list[float]]
    #: Where it was measured. Past the last node its value is held.
    measured: str = Field(min_length=1)
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _whole(self) -> ReferenceShortfall:
        if [len(row) for row in self.percent] != [len(self.load)] * len(self.rpm):
            raise ValueError("the reference needs one value for each rpm and load")
        if any(not -5 <= value <= 15 for row in self.percent for value in row):
            raise ValueError("a reference shortfall outside -5 to 15 %")
        if self.load != [k * LOAD_PER_NODE for k in range(len(self.load))]:
            raise ValueError(f"the load nodes are {LOAD_PER_NODE} apart and start at 0")
        return self

    def at(self, rpm: float, load: float) -> float:
        table = np.asarray(self.percent)
        rows = [np.interp(load, self.load, row) for row in table]
        return 1 + float(np.interp(rpm, self.rpm, rows)) / 100


class FlowCorrection(FrozenStrictModel):
    config: int
    state: int
    hook: Hook
    slot: ReceiveSlot
    ecm: EcmWords
    plausible: Plausible
    limit: CorrectionLimit
    #: A reading this old is dropped.
    timeout_ms: float = Field(gt=0, le=100)
    #: The longest from a message's arrival to the code looking at it. The wait after a
    #: silence is this much longer than the message's rule, which goes by arrival.
    hearing_delay_ms: float = Field(ge=0, le=100)
    #: The live table with the gain in it.
    gain_table: str = Field(min_length=1)
    reference: ReferenceShortfall
    #: The message, from ``measurement_feed.yaml`` beside the recipe.
    message: FeedFrame

    @model_validator(mode="after")
    def _as_the_code_reads_it(self) -> FlowCorrection:
        frame = self.message
        places = (
            frame.pressure_ratio.byte,
            frame.status.byte,
            frame.counter.byte,
            frame.checksum.byte,
            frame.frame.length,
        )
        if places != (0, 4, 5, 6, 7) or frame.no_reading != _NONE:
            raise ValueError("flow.c reads the message's bytes in other places")
        if self.timeout_ms <= frame.silence_ms:
            raise ValueError("a reading has to outlast one lost message")
        step = RPM_COUNTS_PER_NODE * self.ecm.rpm_per_count
        first = self.reference.rpm[0]
        if self.reference.rpm != [first + k * step for k in range(len(self.reference.rpm))]:
            raise ValueError(f"the rpm nodes are {step:g} apart")
        return self

    @property
    def slot_entry(self) -> tuple[int, bytes]:
        """Where the table of messages gets ours, and the four bytes."""
        entry = bytes([1, self.message.frame.length]) + (self.message.frame.id << 5).to_bytes(2)
        return self.slot.entries + 4 * self.slot.index, entry

    @property
    def slot_ram(self) -> int:
        return self.slot.ram + 10 * self.slot.index

    def ticks(self, milliseconds: float) -> float:
        return milliseconds / self.ecm.tick_ms

    def block(self, gain: int) -> bytes:
        """The code's configuration. ``gain`` is the address of its live cell."""
        ecm, allowed, frame = self.ecm, self.plausible, self.message
        head = _HEAD.pack(
            MAGIC,
            self.hook.was,
            ecm.flags,
            ecm.word,
            ecm.factor,
            ecm.barometer,
            ecm.load,
            ecm.rpm,
            ecm.tick,
            self.slot_ram,
            gain,
            self.state,
            round(ecm.rail_kpa * COUNTS_PER_KPA),
        )
        ratio = [round(r / frame.pressure_ratio.scale) for r in allowed.pressure_ratio]
        barometer = [round(kpa * COUNTS_PER_KPA) for kpa in allowed.barometer_kpa]
        words = [
            1 << ecm.skip_bit,
            math.ceil(allowed.min_rpm / ecm.rpm_per_count),
            *barometer,
            allowed.min_factor,
            *ratio,
            round(self.limit.less_percent / 100 * ONE),
            round(self.limit.more_percent / 100 * ONE),
            # The checksum of the id alone, before its last step.
            crc8_j1850(frame.frame.id.to_bytes(2)) ^ 0xFF,
            frame.status.measured,
            math.floor(self.ticks(frame.silence_ms)),
            math.ceil(self.ticks(frame.silence_ms + self.hearing_delay_ms)),
            math.floor(self.ticks(self.timeout_ms)),
            # Two counts is one message missed, which is no silence.
            math.floor(frame.silence_ms / frame.frame.period_ms),
            round(self.reference.rpm[0] / ecm.rpm_per_count),
            len(self.reference.rpm) - 1,
            len(self.reference.load) - 1,
            *(round((1 + p / 100) * ONE) for row in self.reference.percent for p in row),
        ]
        return head + struct.pack(f">{len(words)}H", *words)

    def multiplier(  # noqa: PLR0913
        self,
        *,
        pressure_ratio: float,
        barometer: int,
        factor: int,
        rpm: float,
        load: float,
        gain: float = 1.0,
    ) -> float:
        """What the word is multiplied by. ``barometer`` and ``factor`` are the ECM's own
        numbers: counts of 1/512 kPa, and its pressure factor byte."""
        over = pressure_ratio * (barometer // COUNTS_PER_KPA) - barometer / COUNTS_PER_KPA
        rail = self.ecm.rail_kpa
        shortfall = math.sqrt(rail / (rail - over)) * 256 / factor
        change = gain * (shortfall / self.reference.at(rpm, load) - 1)
        return 1 + min(self.limit.more_percent / 100, max(-self.limit.less_percent / 100, change))

    def most_lean_percent(self, gain: int) -> float:
        """The most fuel the live gain cell ``gain`` can take away, whatever the reading.

        With a good reading it takes away only what the engine does not need. This is for a
        wrong one that the code still takes: full vacuum at the highest barometer, where the
        tune carries most and Nissan's own factor allows for nothing."""
        if not 0 < gain <= WHOLE_GAIN:
            return 0.0
        allowed, rail = self.plausible, self.ecm.rail_kpa
        vacuum = (1 - min(1.0, allowed.pressure_ratio[0])) * allowed.barometer_kpa[1]
        least = math.sqrt(rail / (rail + vacuum)) * 256 / 255
        most = 1 + max(max(row) for row in self.reference.percent) / 100
        change = gain / WHOLE_GAIN * (1 - least / most) * 100
        return min(self.limit.less_percent, max(0.0, change))


#: Why the word was Nissan's, in flow.c's order.
Reason = Literal[
    "free",
    "no_message",
    "engine_slow",
    "barometer_implausible",
    "factor_implausible",
    "gain_invalid",
]
REASONS: tuple[Reason, ...] = (
    "free",
    "no_message",
    "engine_slow",
    "barometer_implausible",
    "factor_implausible",
    "gain_invalid",
)
Hearing = Literal["silent", "waiting", "listening"]
HEARING: tuple[Hearing, ...] = ("silent", "waiting", "listening")


@dataclass(frozen=True)
class FlowState:
    """The code's 48 bytes of RAM. Multipliers are fractions: 1.0 is no change."""

    #: ``free``: the word was the correction's to change, by ``applied``.
    reason: Reason
    hearing: Hearing
    #: The raw pressure ratio in use, or ``None``.
    ratio: int | None
    #: ``None`` when it could not be worked out.
    shortfall: float | None
    reference: float
    #: What a whole gain would multiply by, and what the gain in RAM did.
    would: float
    applied: float
    nissan: int
    word: int
    #: Since start-up, and round again after 65,535.
    runs: int
    corrected: int
    taken: int
    #: Calls that met one, not messages: the same bad message counts every 10 ms.
    bad_checksum: int
    not_measured: int
    out_of_range: int
    silences: int
    counter: int | None


def read_state(data: bytes) -> FlowState:
    """``data`` read from :attr:`FlowCorrection.state` in one request."""
    if len(data) != STATE_SIZE:
        raise ValueError(f"{len(data)} bytes, not {STATE_SIZE}")
    reason, hearing, ratio, shortfall, reference, would, applied, *rest = _STATE.unpack(data)
    if reason >= len(REASONS) or hearing >= len(HEARING):
        raise ValueError(f"reason {reason} and hearing {hearing}: this is not its state")
    nissan, word, runs, corrected, taken, bad, unmeasured, outside, silences, counter = rest[:10]
    return FlowState(
        reason=REASONS[reason],
        hearing=HEARING[hearing],
        ratio=None if ratio == _NONE else ratio,
        shortfall=shortfall / ONE if shortfall else None,
        reference=reference / ONE,
        would=would / ONE,
        applied=applied / ONE,
        nissan=nissan,
        word=word,
        runs=runs,
        corrected=corrected,
        taken=taken,
        bad_checksum=bad,
        not_measured=unmeasured,
        out_of_range=outside,
        silences=silences,
        counter=None if counter == _NONE else counter,
    )


__all__ = [
    "HEARING",
    "MAGIC",
    "ONE",
    "REASONS",
    "STATE_SIZE",
    "WHOLE_GAIN",
    "FlowCorrection",
    "FlowState",
    "ReferenceShortfall",
    "read_state",
]
