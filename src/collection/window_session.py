"""Which diagnostic session a window request is sent in (W12.E5).

Nissan's program reads RAM (service 0x23) and DIDs (0x22) in the same session, 0xC0,
only while two RAM words say so: ``0xFFFF6242`` bit 0 set and bit 1 clear, and
``0xFFFF43CD`` 8 or 0 (handler ``0x0D1BE0``, the same bytes in the truck's program and
the bench ECM's). The truck reads that way. The bench ECM, with no body computer or key,
holds 0006 there and answers ``7F 23 22`` in 0xC0, and every ``mem:`` channel was blank.
The handler always reads in the session ``access.memory_session`` names (0xFB), where
DIDs are refused.

So RAM is asked for in the DID session first, as always. Only an ECM that refuses it there
with 0x22 and answers the same read in the memory session gets the switches, from then on:
about 1 ms each (measured 2027-01-01). Every window request goes through
:meth:`WindowSession.ready`, so none is sent in a session that refuses it.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from src.collection.can_obd_io import QueryResult
from src.collection.isotp import nrc_name
from src.collection.obd_scheduler import PollRequest
from src.collection.obd_scheduler.spec import SessionControlResult

log = logging.getLogger(__name__)

#: conditionsNotCorrect: the handler's answer when the session is the wrong one, and also
#: for an address it does not read, whatever the session.
NRC_CONDITIONS_NOT_CORRECT = 0x22


class WindowSession:
    """The session the ECM is in during a Mode 22 window, and the one RAM needs.

    ``enter`` sends ``10 <session>``. ``memory_session`` is ``None`` when the vehicle names
    none: then nothing here ever sends anything."""

    def __init__(
        self,
        did_session: int | None,
        memory_session: int | None,
        enter: Callable[[int], SessionControlResult],
    ) -> None:
        self._did_session = did_session
        self._memory_session = memory_session if memory_session != did_session else None
        self._enter = enter
        self._current = did_session
        #: RAM was refused in the DID session and answered in the memory session.
        self.memory_needs_switch = False
        #: Session requests sent here since :meth:`take_sent`, for the budget.
        self._sent = 0
        self._switches = 0
        self._refusals: Counter[str] = Counter()

    def reset(self) -> None:
        """The window controller sent a session request: an open window is in the DID session."""
        self._current = self._did_session

    def take_sent(self) -> int:
        sent, self._sent = self._sent, 0
        return sent

    def ask(self, request: PollRequest, query: Callable[[], QueryResult]) -> QueryResult:
        """``query()``, in the session ``request`` is answered in."""
        if not request.in_session_window and request.kind != "identification":
            return query()
        failed = self.ready(memory=request.kind == "memory")
        if failed is not None:
            return failed
        result = query()
        if (
            request.kind != "memory"
            or result.negative_response_code != NRC_CONDITIONS_NOT_CORRECT
            or self._memory_session is None
            or self._current != self._did_session
        ):
            return result
        # The session, or the address? Only the memory session's answer can tell.
        if self._switch(self._memory_session) is not None:
            self._switch_back()
            return result
        again = query()
        if again.response is None:
            self._switch_back()
            # Not heard out is not a refusal: the read is still owed.
            return again if again.interrupted else result
        self.memory_needs_switch = True
        log.info(
            "the ECM refuses RAM reads in session 0x%02X and answers them in 0x%02X: "
            "switching around them",
            self._did_session or 0,
            self._memory_session,
        )
        return again

    def ready(self, *, memory: bool) -> QueryResult | None:
        """Get into the session a request needs. ``None`` when the ECM is in it, else
        what became of the request instead."""
        wanted = self._memory_session if memory and self.memory_needs_switch else self._did_session
        if wanted is None or wanted == self._current:
            return None
        failed = self._switch(wanted)
        if failed is not None and wanted == self._memory_session:
            self._switch_back()
        return failed

    def snapshot(self) -> dict[str, Any]:
        """``/status`` ``obd_scheduler.did_profile.memory_session``."""
        in_use = self._memory_session if self.memory_needs_switch else self._did_session
        return {
            "session": None if in_use is None else f"0x{in_use:02X}",
            "switches": self._switches,
            #: Sessions the ECM would not enter, by session and refusal code.
            "refusals": dict(sorted(self._refusals.items())),
        }

    def _switch_back(self) -> None:
        if self._did_session is not None and self._current != self._did_session:
            self._switch(self._did_session)

    def _switch(self, session: int) -> QueryResult | None:
        result = self._enter(session)
        if result.interrupted:
            # Somebody else had the ECM; the request itself never went out.
            return QueryResult(sent=False, interrupted=True)
        self._sent += 1
        if result.ok:
            self._current = session
            self._switches += 1
            return None
        # A silent one may have switched all the same, so the next request asks again.
        self._current = None if result.silent else self._current
        nrc = result.negative_response_code
        why = "no answer" if nrc is None else f"0x{nrc:02X} {nrc_name(nrc)}"
        name = f"0x{session:02X}: {why}"
        if name not in self._refusals:
            log.warning("the ECM did not enter session %s", name)
        self._refusals[name] += 1
        return replace(QueryResult(), negative_response_code=nrc)


__all__ = ["NRC_CONDITIONS_NOT_CORRECT", "WindowSession"]
