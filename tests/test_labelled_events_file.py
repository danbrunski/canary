"""The Xterra's real labelled events (A02.7) cover every flash's LTFT reset.

The label file is data, but two facts about it are constraints: no flash after
the 2026-09-20 one may sit outside a cleared-LTFT interval (the evaluation
would score the drives after it as ordinary normal), and the file may not
decide a ``corpus_boundary`` the operator has not (the L01.7 fuel-pump
boundary is an open question; flashes carry their own boundaries).
"""

from __future__ import annotations

from datetime import datetime

from src.analysis.labelled_events import (
    LABELLED_EVENTS_FILENAME,
    LabelledEventRegistry,
    load_labelled_events,
)
from src.paths import REPO_ROOT
from src.vehicle.tune_revisions import load_tune_revisions

DATA = REPO_ROOT / "data" / "nissan-xterra-2008"
FIRST_LTFT_WINDOW = datetime.fromisoformat("2026-09-21T03:08:45.954035+00:00")


def _events() -> LabelledEventRegistry:
    registry = load_tune_revisions(DATA / "tune_revisions.yaml")
    assert registry is not None
    return load_labelled_events(DATA / LABELLED_EVENTS_FILENAME, tune_registry=registry)


def test_every_flash_since_the_2026_09_20_one_is_inside_a_cleared_ltft_interval() -> None:
    events = _events().events
    ltft = [e for e in events if e.kind == "novelty" and e.id.startswith("ltft-cleared-flash")]
    flashes = [e for e in events if e.id.startswith("flash-") and e.start >= FIRST_LTFT_WINDOW]

    assert len(flashes) >= 5
    outside = [f.id for f in flashes if not any(e.start <= f.start <= e.end for e in ltft)]
    assert outside == []


def test_the_open_ltft_interval_says_it_is_open() -> None:
    """A relearn nobody has seen is ``last_observation``, never a measured end."""
    ltft = {e.id: e for e in _events().events if e.id.startswith("ltft-cleared-flash")}

    assert ltft["ltft-cleared-flash-2026-09-20"].end_basis == "measured"
    assert ltft["ltft-cleared-flash-2026-11-10"].end_basis == "last_observation"


def test_the_supercharger_build_is_the_only_hand_written_corpus_boundary() -> None:
    """Every other boundary is a derived flash; the hand-written labels leave it to the operator.

    The supercharger build is the one the label file was told to mark (its header, before the
    install): an engine with a blower shares no "normal" with the one before it."""
    labelled = [
        e.id for e in _events().events if e.corpus_boundary and not e.id.startswith("flash-")
    ]
    assert labelled == ["supercharger-build-2026-12-25"]
