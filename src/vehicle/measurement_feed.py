"""The frame CANary sends its pressure and temperature readings in (H10.12).

``measurement_feed.yaml`` says which id and which byte holds what, and
``can_ids.yaml`` which ids the vehicle's bus already uses. Both are found by
:func:`~src.vehicle.platforms.vehicle_data_file`: the generation's, unless the
vehicle has its own.

:func:`load_feed_frame` refuses an id that anything else uses, or that would win
arbitration against one of the vehicle's own broadcasts. A vehicle whose own
recordings were not counted for ``can_ids.yaml`` is refused too, although its
generation shares the file: nobody has looked at what its bus carries.

What is sent, when and by whom: :mod:`src.collection.measurement_feed`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import yaml
from pydantic import Field, ValidationError, model_validator

from src.config import CanaryConfig
from src.strict_model import StrictModel
from src.vehicle.profiles.scope import config_data_file
from src.yaml_load import load_yaml

FRAME_FILE = "measurement_feed.yaml"
IDS_FILE = "can_ids.yaml"

#: What a frame's values are. The names are the file's ``status`` keys.
FeedStatus = Literal["measured", "stale", "sensor_fault", "synthetic"]
STATUSES: tuple[FeedStatus, ...] = ("measured", "stale", "sensor_fault", "synthetic")


class FeedFrameError(ValueError):
    """The frame may not be sent on this vehicle's bus, and why."""


class KnownIds(StrictModel):
    ids: list[int] = Field(min_length=1)
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _eleven_bits(self) -> KnownIds:
        wrong = [i for i in self.ids if not 0 <= i <= 0x7FF]
        if wrong:
            raise ValueError(f"not 11-bit ids: {wrong}")
        return self


class DiagnosticRange(StrictModel):
    """Reserved whole, whether or not a capture shows an id of it."""

    first: int = Field(ge=0, le=0x7FF)
    last: int = Field(ge=0, le=0x7FF)
    evidence: str = Field(min_length=1)


class VehicleCanIds(StrictModel):
    """``can_ids.yaml``."""

    schema_version: Literal[1]
    #: Profile name of each vehicle whose recordings are in it, and how much of
    #: them there was.
    counted_on: dict[str, str] = Field(min_length=1)
    broadcast: KnownIds
    firmware: KnownIds
    #: The controller's own error frames, stored under these numbers. No node
    #: sends them.
    error_classes: KnownIds
    once: KnownIds
    diagnostic: DiagnosticRange

    def known(self) -> frozenset[int]:
        diagnostic = range(self.diagnostic.first, self.diagnostic.last + 1)
        listed = (self.broadcast, self.firmware, self.error_classes, self.once)
        return frozenset({*(i for group in listed for i in group.ids), *diagnostic})

    def refusal(self, can_id: int) -> str | None:
        """Why nothing may be sent on ``can_id``, or ``None``."""
        if can_id in self.known():
            return f"0x{can_id:03X} is one of the ids this vehicle's bus uses"
        reserved = range(self.diagnostic.first, self.diagnostic.last + 1)
        ahead = [i for i in self.broadcast.ids if i > can_id and i not in reserved]
        if ahead:
            return (
                f"0x{can_id:03X} would go ahead of the vehicle's own "
                f"0x{min(ahead):03X}: a lower id wins the bus"
            )
        return None


def _uncounted(ids: VehicleCanIds, profile: str | None, path: object) -> str | None:
    """Why ``ids`` says nothing about ``profile``'s bus, or ``None``."""
    if profile is None:
        return f"this config names no vehicle, and {path} counts for those it names only"
    if profile in ids.counted_on:
        return None
    return (
        f"{path} was counted on {', '.join(sorted(ids.counted_on))}, not on {profile}, whose bus "
        f"may carry other ids. To add it: record a drive, run `python -m tools.count_can_ids "
        f"<its sessions> --known {path}` on a laptop, put each id marked NEW in the file, and "
        f"{profile} under counted_on"
    )


class FeedFrameId(StrictModel):
    id: int = Field(ge=0, le=0x7FF)
    length: int = Field(ge=1, le=8)
    period_ms: float = Field(ge=5.0, le=1000.0)
    evidence: str = Field(min_length=1)


class ValueField(StrictModel):
    """Two bytes, big-endian: ``value = raw * scale + offset``."""

    byte: int = Field(ge=0, le=6)
    scale: float = Field(gt=0.0, allow_inf_nan=False)
    offset: float = Field(allow_inf_nan=False)


class ByteField(StrictModel):
    byte: int = Field(ge=0, le=7)


class StatusField(ByteField):
    measured: int = Field(ge=1, le=255)
    stale: int = Field(ge=1, le=255)
    sensor_fault: int = Field(ge=1, le=255)
    synthetic: int = Field(ge=1, le=255)

    def codes(self) -> dict[FeedStatus, int]:
        return {name: getattr(self, name) for name in STATUSES}


@dataclass(frozen=True)
class FeedValues:
    """One frame, read back."""

    status: FeedStatus
    counter: int
    pressure_ratio: float | None
    charge_temp_c: float | None


class FeedFrame(StrictModel):
    """``measurement_feed.yaml``."""

    schema_version: Literal[1]
    frame: FeedFrameId
    pressure_ratio: ValueField
    charge_temp_c: ValueField
    no_reading: int = Field(ge=0, le=0xFFFF)
    status: StatusField
    counter: ByteField
    checksum: ByteField
    stale_after_ms: float = Field(gt=0.0, le=1000.0)
    #: After a silence this long, no frame is used for as long again.
    silence_ms: float = Field(gt=0.0, le=1000.0)
    baro_stale_after_s: float = Field(gt=0.0, le=3600.0)
    reader: str = Field(min_length=1)

    @model_validator(mode="after")
    def _every_byte_once(self) -> FeedFrame:
        used = [
            self.pressure_ratio.byte,
            self.pressure_ratio.byte + 1,
            self.charge_temp_c.byte,
            self.charge_temp_c.byte + 1,
            self.status.byte,
            self.counter.byte,
            self.checksum.byte,
        ]
        if len(set(used)) != len(used) or max(used) >= self.frame.length:
            raise ValueError(
                f"bytes {sorted(used)} of a frame of {self.frame.length}: each needs its own"
            )
        codes = self.status.codes()
        if len(set(codes.values())) != len(codes):
            raise ValueError(f"two statuses share a code: {codes}")
        if self.silence_ms <= 2 * self.frame.period_ms:
            raise ValueError("silence_ms: one missing frame is not a silence, so over two periods")
        return self

    def checksum_of(self, data: bytes) -> int:
        others = bytes(b for at, b in enumerate(data) if at != self.checksum.byte)
        return crc8_j1850(self.frame.id.to_bytes(2, "big") + others)

    def read(self, data: bytes) -> FeedValues:
        """The frame's values. ``ValueError`` when it is not one of these.

        What the frame says, not whether to believe it: :class:`FeedReader`."""
        if len(data) != self.frame.length:
            raise ValueError(f"{len(data)} bytes, not {self.frame.length}")
        if data[self.checksum.byte] != self.checksum_of(data):
            raise ValueError(f"checksum of {data.hex()} is wrong")
        names = {code: name for name, code in self.status.codes().items()}
        code = data[self.status.byte]
        if code not in names:
            raise ValueError(f"status {code} is none of {names}")
        return FeedValues(
            status=names[code],
            counter=data[self.counter.byte],
            pressure_ratio=self._value(self.pressure_ratio, data),
            charge_temp_c=self._value(self.charge_temp_c, data),
        )

    def _value(self, field: ValueField, data: bytes) -> float | None:
        raw = int.from_bytes(data[field.byte : field.byte + 2], "big")
        return None if raw == self.no_reading else raw * field.scale + field.offset


class FeedReader:
    """A listener that follows the file's ``reader`` rule.

    A frame's status is as old as its hand-over to the CAN controller. A frame
    that nobody acknowledged is repeated until a module wakes, so the first ones
    after a silence can be hours old and look ``measured``: one as a rule, two if
    another was tried after a second. They come back to back, and a new one no
    sooner than they are gone. So nothing is used for ``silence_ms`` after a
    silence, which costs three good frames."""

    def __init__(self, frame: FeedFrame, *, wanted: FeedStatus = "measured") -> None:
        self._frame = frame
        #: ``synthetic`` is for judging a bench, never for using its values.
        self._wanted = wanted
        self._heard_at: float | None = None
        self._use_from = 0.0
        self._counter: int | None = None

    def take(self, data: bytes, at: float) -> FeedValues | None:
        """The values of a frame heard ``at`` (seconds, any steady clock), or
        ``None``: no measurement."""
        try:
            values = self._frame.read(data)
        except ValueError:
            return None
        before, self._heard_at = self._heard_at, at
        counter, self._counter = self._counter, values.counter
        silence = self._frame.silence_ms / 1000
        if before is None or at - before > silence:
            self._use_from = at + silence
        unusable = counter == values.counter or values.status != self._wanted
        if unusable or at < self._use_from:
            return None
        return values


def crc8_j1850(data: bytes) -> int:
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc << 1 ^ 0x1D) & 0xFF if crc & 0x80 else crc << 1
    return crc ^ 0xFF


def load_feed_frame(config: CanaryConfig) -> FeedFrame:
    """The scoped vehicle's frame, checked against the ids its bus uses.

    ``FileNotFoundError`` when either file is missing, :class:`FeedFrameError`
    when the frame may not be sent."""
    found = config_data_file(config, FRAME_FILE)
    ids_found = config_data_file(config, IDS_FILE)
    try:
        frame = FeedFrame.model_validate(load_yaml(found.path.read_text()))
    except (yaml.YAMLError, ValidationError) as exc:
        raise FeedFrameError(f"{found} is invalid: {exc}") from exc
    try:
        ids = VehicleCanIds.model_validate(load_yaml(ids_found.path.read_text()))
    except (yaml.YAMLError, ValidationError) as exc:
        raise FeedFrameError(f"{ids_found} is invalid: {exc}") from exc
    refusal = _uncounted(ids, config.scoped_profile, ids_found) or ids.refusal(frame.frame.id)
    if refusal is not None:
        raise FeedFrameError(f"{found.path.name}: {refusal}")
    return frame


__all__ = [
    "FRAME_FILE",
    "IDS_FILE",
    "STATUSES",
    "FeedFrame",
    "FeedFrameError",
    "FeedReader",
    "FeedStatus",
    "FeedValues",
    "VehicleCanIds",
    "crc8_j1850",
    "load_feed_frame",
]
