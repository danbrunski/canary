"""The envelope every tool that mints evidence shares (R25.5).

Six modules each built :class:`~src.evidence.records.Evidence` by hand: the
vehicle, provenance and conditions, one :class:`~src.evidence.records.SourceRef`
whose window was also the record's validity, the quality block, the label merge,
the ledger append. They disagreed on small things nobody chose: the window of a
session with no footer statistics was read three times (``utc_datetime`` on one
copy and not another, three error messages), and a refusal was a second
hand-built record that could drift from the first.

:class:`EvidenceEnvelope` is what a minted record has in common, stated once:

* the fixed part is the constructor: who (vehicle, provenance), under what
  regime (conditions), about what (subject, incident), from where (session,
  channels, window), resting on which inputs and policy, with which labels,
  flags and clock basis;
* :meth:`~EvidenceEnvelope.record` adds one result (values, counts, labels) and
  appends it;
* :meth:`~EvidenceEnvelope.unevaluable` is the refusal: the same envelope, no
  values, a named reason (:data:`~src.evidence.records.UNEVALUABLE_REASONS`), and
  an ``empty_kind`` label when the tool says which kind of empty it is.

A tool whose records differ in part of the fixed header (the comparison's
``pairs`` hash exists only once it has pairs) derives a second envelope with
:func:`dataclasses.replace` rather than writing a second record by hand.

Layer 1: it reads a session's Parquet footers for the window
(:func:`session_window`), so, unlike :mod:`~src.evidence.records`, it is not
imported by ``src.evidence`` itself and not stdlib-and-pydantic only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from src.evidence.ledger import MemoryLedger
from src.evidence.records import (
    Conditions,
    Evidence,
    Provenance,
    Quality,
    Quantity,
    Result,
    SourceRef,
    UnevaluableReason,
    VehicleIdentity,
)
from src.storage.session_files import session_footer_span
from src.storage.sessions import session_started_at
from src.timefmt import utc_datetime

__all__ = ["EvidenceEnvelope", "session_window"]


def session_window(session: Path) -> tuple[datetime, datetime]:
    """The time a stored session spans: its Parquet footers' first and last
    timestamp, else the start its directory name carries (both ends).

    Evidence needs the window it rests on, so a session with neither is refused
    here rather than stamped with a window nobody read.
    """
    span = session_footer_span(session)
    if span.first is not None and span.last is not None:
        return utc_datetime(span.first), utc_datetime(span.last)
    started = session_started_at(session.name)
    if started is None:
        raise ValueError(
            f"{session.name}: no footer timestamps and no parseable start; evidence "
            "needs the window it rests on"
        )
    return utc_datetime(started), utc_datetime(started)


@dataclass(frozen=True, kw_only=True)
class EvidenceEnvelope:
    """One evidence subject's shared envelope; ``record`` appends one result.

    ``session`` is the :class:`~src.evidence.records.SourceRef` session name (a
    drive built of several sessions joins them with commas), ``channels`` what the
    tool read, and ``window`` the span of the source, which is also the record's
    validity unless ``valid`` says otherwise. ``sources`` states the
    :class:`~src.evidence.records.SourceRef` s itself (a record resting on several
    drives, or on one whose counts are the caller's) and replaces ``session``,
    ``channels`` and ``window``. ``labels`` and ``flags`` are the record's own; a
    result's ``extra`` is merged over the labels. ``now`` is the ledger's record
    time (``None``: its clock).
    """

    ledger: MemoryLedger
    vehicle: VehicleIdentity
    provenance: Provenance
    conditions: Conditions
    subject: str
    inputs: dict[str, str]
    policy: dict[str, Any]
    timestamp_basis: str | None
    session: str | None = None
    channels: tuple[str, ...] = ()
    window: tuple[datetime, datetime] | None = None
    valid: tuple[datetime, datetime | None] | None = None
    sources: tuple[SourceRef, ...] | None = None
    incident: str | None = None
    labels: dict[str, str] = field(default_factory=dict)
    flags: tuple[str, ...] = ()
    now: datetime | None = None

    #: :func:`session_window`, reachable from the envelope a tool already holds.
    session_window = staticmethod(session_window)

    def record(
        self,
        result: Result,
        *,
        values: dict[str, Quantity] | None = None,
        n: int = 0,
        n_samples: int | None = None,
        extra: dict[str, str] | None = None,
        window: tuple[datetime, datetime] | None = None,
    ) -> str:
        """Append one result; returns the stored record's id.

        ``n`` counts the observations the values rest on and, unless
        ``n_samples`` says the source holds a different number, the samples in
        the window. ``window`` replaces the envelope's for this record.
        """
        span = window or self.window
        sources = self.sources
        if sources is None:
            if span is None or self.session is None:
                raise ValueError("an envelope without sources states its session and window")
            sources = (
                SourceRef(
                    session=self.session,
                    window_start=span[0],
                    window_end=span[1],
                    channels=self.channels,
                    n_samples=n if n_samples is None else n_samples,
                ),
            )
        if self.valid is not None:
            valid_from, valid_to = self.valid
        elif span is not None:
            valid_from, valid_to = span
        else:
            raise ValueError("an envelope states when the record was true: a window or `valid`")
        evidence = Evidence(
            vehicle=self.vehicle,
            provenance=self.provenance,
            conditions=self.conditions,
            valid_from=valid_from,
            valid_to=valid_to,
            subject=self.subject,
            incident=self.incident,
            sources=sources,
            input_hashes=self.inputs,
            policy=self.policy,
            values=values or {},
            labels={**self.labels, **(extra or {})},
            quality=Quality(
                n_observations=n, timestamp_basis=self.timestamp_basis, flags=self.flags
            ),
            result=result,
        )
        return self.ledger.append(evidence, now=self.now).id

    def unevaluable(
        self,
        reason: UnevaluableReason,
        detail: str,
        kind: str | None = None,
        *,
        extra: dict[str, str] | None = None,
    ) -> str:
        """A refusal as evidence: no values, no residual, the reason named.

        ``kind`` is the tool's ``empty_kind`` label (which kind of empty this
        is: ``not_captured``, ``no_eligible_rows``, ...); a tool that does not
        say leaves the label off, as its refusals always did.
        """
        labels = {**(extra or {}), **({"empty_kind": kind} if kind is not None else {})}
        return self.record(
            Result(status="unevaluable", reason=reason, detail=detail), extra=labels or None
        )
