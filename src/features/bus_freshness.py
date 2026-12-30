"""When the broadcast bus was last heard, for ``vehicle_state`` (P02.10, R27.6).

Freshness reads the raw frame stream: every CAN frame whose id has a binding
or a DBC message is the bus being alive, whether or not the storage change
filter keeps it. The decoded channels' observation ages follow the
change-only stream, where an unchanged id is observed once per re-write
interval, so they cannot answer this alone.

Pure: no I/O and no clock of its own. The live source replaces it with a
fresh instance on ``reset`` (the replay-isolation boundary).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from src.can_ids import parse_can_channel
from src.telemetry import TelemetryRecord
from src.timefmt import assume_utc

#: A longer gap than this between two of the ECM's own frames means it stopped. On the
#: bench ECM (2026-12-29) they come 10.6 ms apart at most, and the shortest stop a key-off
#: caused was 1.75 s.
ECM_STOP_GAP = timedelta(seconds=0.2)


@dataclass(frozen=True)
class EcmHeard:
    """When the ECM itself was last heard, by the frame it sends engine speed in."""

    last_at: datetime | None = None
    #: Stops since this source started, each ended by the ECM being heard again.
    stops: int = 0
    #: Its last frame before the newest stop.
    stopped_at: datetime | None = None


@dataclass
class BusFreshness:
    """The newest decodable CAN frame's stamp, and the ECM's own.

    ``decodable_can_ids`` and ``ecm_can_id`` are fixed by the source's bindings
    and DBC database at construction; the rest is the state.
    """

    decodable_can_ids: frozenset[int] = frozenset()
    last_frame_at: datetime | None = None
    #: ``None`` when no binding says which frame carries engine speed.
    ecm_can_id: int | None = None
    ecm: EcmHeard = EcmHeard()

    def decodes(self, record: TelemetryRecord) -> bool:
        """Whether a raw CAN frame's id has a binding or a DBC message."""
        if not self.decodable_can_ids:
            return False
        can_id = parse_can_channel(record.channel)
        return can_id is not None and can_id in self.decodable_can_ids

    def observe(self, record: TelemetryRecord) -> None:
        """Stamp a raw CAN frame that decodes, kept by the change filter or not."""
        if not self.decodes(record):
            return
        self.last_frame_at = at = assume_utc(record.timestamp)
        if self.ecm_can_id is None or parse_can_channel(record.channel) != self.ecm_can_id:
            return
        heard = self.ecm
        if heard.last_at is not None and at - heard.last_at > ECM_STOP_GAP:
            self.ecm = EcmHeard(at, heard.stops + 1, heard.last_at)
        else:
            self.ecm = EcmHeard(at, heard.stops, heard.stopped_at)

    def cleared(self) -> BusFreshness:
        """The same source with nothing heard yet."""
        return BusFreshness(self.decodable_can_ids, ecm_can_id=self.ecm_can_id)

    def seed(self, heard_at: datetime) -> None:
        """When the bus was last heard before this process started.

        Freshness only ever compares this against the 10 s threshold, so a
        stored stamp cannot make a sleeping bus look alive; it makes a
        restart report "silent for 3 h" instead of "never heard". A frame
        seen since start always wins.
        """
        if self.last_frame_at is None:
            self.last_frame_at = assume_utc(heard_at)

    def frame_age_seconds(self, now: datetime) -> float | None:
        """Seconds since the newest decodable frame at ``now``, or ``None``."""
        if self.last_frame_at is None:
            return None
        return (assume_utc(now) - self.last_frame_at).total_seconds()

    def ecm_age_seconds(self, now: datetime) -> float | None:
        """Seconds since the ECM's own frame at ``now``, or ``None`` if never heard."""
        if self.ecm.last_at is None:
            return None
        return (assume_utc(now) - self.ecm.last_at).total_seconds()


__all__ = ["ECM_STOP_GAP", "BusFreshness", "EcmHeard"]
