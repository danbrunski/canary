"""The GPS receivers a vehicle has carried, and how late each one's speed is.

GPS speed is stored when it is received, a while after the instant it
describes. How long is a property of the receiver (its filter and its link),
not of the drive, so it is declared once per receiver, with the period the
receiver was fitted: ``gnss_receivers.yaml`` in the vehicle's profile. A
vehicle or a period with no entry has no declared delay; the reader then has to
settle one from the drive itself or refuse
(:mod:`src.analysis.rolling_circumference`, M01.11).

The declared delay is the median of the drives' own fits, listed beside it, so
it cannot drift from its evidence. Those fits read only engine speed and GPS
speed: the delay is never tuned on the result it is used for.
"""

from __future__ import annotations

import statistics
from datetime import datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import AwareDatetime, Field, ValidationError, model_validator

from src.strict_model import StrictModel
from src.timefmt import as_utc
from src.yaml_load import load_yaml

GNSS_RECEIVERS_FILENAME = "gnss_receivers.yaml"
#: A declared delay may be rounded to the fits' own 0.05 s step, no further.
ROUNDING_S = 0.025


class SpeedDelay(StrictModel):
    """How late the receiver's speed is, and the drives that say so."""

    seconds: float = Field(ge=0.0, le=10.0)
    #: Session name to that drive's own fitted delay, seconds: only drives
    #: whose independent halves agreed.
    drive_fits_s: dict[str, float] = Field(min_length=3)
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _is_the_median(self) -> SpeedDelay:
        median = statistics.median(self.drive_fits_s.values())
        if abs(self.seconds - median) > ROUNDING_S + 1e-9:
            raise ValueError(
                f"speed_delay.seconds is {self.seconds:g} but the median of its "
                f"{len(self.drive_fits_s)} drive fits is {median:g}"
            )
        return self


class GnssReceiver(StrictModel):
    """One receiver over the period it was fitted."""

    id: str = Field(min_length=1)
    description: str = Field(min_length=1)
    fitted_from: AwareDatetime
    #: ``None`` while it is still fitted.
    fitted_until: AwareDatetime | None = None
    speed_delay: SpeedDelay

    @model_validator(mode="after")
    def _ordered(self) -> GnssReceiver:
        if self.fitted_until is not None and self.fitted_until <= self.fitted_from:
            raise ValueError(f"receiver {self.id}: fitted_until is not after fitted_from")
        return self

    def covers(self, when: datetime) -> bool:
        return self.fitted_from <= when and (self.fitted_until is None or when < self.fitted_until)


class GnssReceivers(StrictModel):
    """``gnss_receivers.yaml``."""

    schema_version: Literal[1]
    receivers: list[GnssReceiver] = Field(min_length=1)

    @model_validator(mode="after")
    def _one_at_a_time(self) -> GnssReceivers:
        ids = [r.id for r in self.receivers]
        if len(set(ids)) != len(ids):
            raise ValueError(f"receiver ids repeat: {ids}")
        ordered = sorted(self.receivers, key=lambda r: r.fitted_from)
        for a, b in zip(ordered, ordered[1:], strict=False):
            if a.fitted_until is None or a.fitted_until > b.fitted_from:
                raise ValueError(f"receivers {a.id} and {b.id} are fitted at the same time")
        return self

    def at(self, when: datetime) -> GnssReceiver | None:
        """The receiver fitted at ``when`` (a naive time is UTC), if one is declared."""
        return next((r for r in self.receivers if r.covers(as_utc(when))), None)


def load_gnss_receivers(path: Path) -> GnssReceivers | None:
    """The receivers ``path`` declares; ``None`` when the vehicle has no file.

    A file that does not parse or validate raises ``ValueError`` naming it: a
    broken declaration must not read as "none declared"."""
    if not path.exists():
        return None
    try:
        return GnssReceivers.model_validate(load_yaml(path.read_text()))
    except (yaml.YAMLError, ValidationError) as exc:
        raise ValueError(f"{path} is invalid: {exc}") from exc


__all__ = [
    "GNSS_RECEIVERS_FILENAME",
    "GnssReceiver",
    "GnssReceivers",
    "SpeedDelay",
    "load_gnss_receivers",
]
