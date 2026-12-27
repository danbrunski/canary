"""No model is trained or refitted across a labelled corpus boundary (supercharger P1).

The Xterra was naturally aspirated until 2026-11-12 and supercharged from
2026-12-25. On 2026-12-26 its default training corpus held sessions of both
engines, and every trainer took them all: the one flag that could keep them
apart, ``--since-boundary``, read only the vehicle ledger, which on the laptop
has no boundary.

Each entry point is driven through its own command line and stopped at the
first feature frame, so "refused" means refused before any training work.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime
from pathlib import Path

import pandas as pd
import pytest

from scripts import (
    refit_behavior_models,
    retrain,
    sequence_bakeoff,
    train_anomaly_model,
    train_lstm,
    train_tcn,
)
from src.analysis.refit import refit_all
from src.config import CanaryConfig
from src.control.jobs import JobController
from src.models import training_entry, training_inputs
from src.models.evaluation_corpus import (
    CORPUS_SPANS_BOUNDARY,
    CorpusBoundaryError,
    holdout_by_drive,
    refuse_corpus_across_boundary,
    refuse_spans_across_boundary,
    retrain_holdouts,
)
from src.vehicle.labelled_events import CorpusBoundary, labelled_boundaries, latest_corpus_boundary
from src.vehicle.vehicle_ledger import VehicleLedgerStore
from tests.builders import write_obd_session
from tests.configs import retrain_argv, write_isolated_config

BUILD = "supercharger-build"
BUILD_DAY = "2026-06-01"
OLD = ("2026-05-01T120000", "2026-05-02T120000", "2026-05-03T120000", "2026-05-04T120000")
NEW = ("2026-06-10T120000", "2026-06-11T120000", "2026-06-12T120000")


def _labels(tmp_path: Path, *boundaries: tuple[str, str]) -> None:
    """The vehicle's label file, marking each ``(id, day)`` a corpus boundary."""
    path = tmp_path / "vehicle" / "labelled_events.yaml"
    path.parent.mkdir(exist_ok=True)
    events = "".join(
        f"  - {{id: {name}, kind: intervention, title: A build, start: {day}T00:00:00Z, "
        f"end: {day}T00:00:00Z, end_basis: approximate, corpus_boundary: true, "
        "provenance: a test}\n"
        for name, day in boundaries
    )
    path.write_text(f"schema_version: 1\nevents:\n{events}")


def _ledger(tmp_path: Path, day: date) -> None:
    VehicleLedgerStore(tmp_path / "vehicle_ledger.jsonl").record(
        occurred_at=day, kind="mod", title="Fuel pump", corpus_boundary=True
    )


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    """One vehicle whose tracked data and ledger are under ``tmp_path``."""
    return write_isolated_config(
        tmp_path,
        storage=tmp_path / "sessions",
        profiles={"enabled": False},
        daemon={
            "vehicle_ledger": tmp_path / "vehicle_ledger.jsonl",
            "afr_calibration": tmp_path / "vehicle" / "afr_calibration.yaml",
        },
    )


@pytest.fixture
def config(config_path: Path) -> CanaryConfig:
    return CanaryConfig.from_yaml(config_path)


def _record(tmp_path: Path, *names: str) -> list[Path]:
    root = tmp_path / "sessions"
    return [
        write_obd_session(
            root,
            name,
            rows=5,
            start_epoch=datetime.strptime(name, "%Y-%m-%dT%H%M%S").replace(tzinfo=UTC).timestamp(),
        )
        for name in names
    ]


# ---------------------------------------------------------------------------
# Every entry point, through its own argv
# ---------------------------------------------------------------------------

#: ``(tmp_path, config, extra argv) -> exit code``.
Entry = Callable[[Path, Path, Sequence[str]], int]


def _retrain(tmp_path: Path, config: Path, extra: Sequence[str]) -> int:
    return retrain.main(retrain_argv(tmp_path, *_root(tmp_path), "--all", *extra, config=config))


def _refit(tmp_path: Path, config: Path, extra: Sequence[str]) -> int:
    out = ["--out", str(tmp_path / "behavior_models.yaml")]
    return refit_behavior_models.main(
        ["--config", str(config), *_root(tmp_path), "--all", *out, *extra]
    )


def _plain(main: Callable[[Sequence[str]], int], *always: str) -> Entry:
    def run(tmp_path: Path, config: Path, extra: Sequence[str]) -> int:
        out = ["--out", str(tmp_path / "out")]
        return main(["--config", str(config), *_root(tmp_path), *out, *extra, *always])

    return run


def _bakeoff(tmp_path: Path, config: Path, extra: Sequence[str]) -> int:
    """The bake-off demands ``--evaluate``, and cannot carve a calibration
    holdout from sessions this small: both default to the newest sessions."""
    *_, calibration, evaluation = sorted((tmp_path / "sessions").iterdir(), key=lambda s: s.name)
    held: list[str] = []
    for flag, session in (("--calibration-sessions", calibration), ("--evaluate", evaluation)):
        if flag not in extra:
            held += [flag, str(session)]
    return _plain(sequence_bakeoff.main)(tmp_path, config, [*extra, *held])


def _root(tmp_path: Path) -> list[str]:
    return ["--sessions-root", str(tmp_path / "sessions")]


ENTRIES: dict[str, Entry] = {
    "retrain": _retrain,
    "refit_behavior_models": _refit,
    "train_anomaly_model": _plain(train_anomaly_model.main),
    "train_lstm": _plain(train_lstm.main),
    "train_tcn": _plain(train_tcn.main),
    "sequence_bakeoff": _bakeoff,
}

every_entry = pytest.mark.parametrize("entry", list(ENTRIES.values()), ids=list(ENTRIES))


class _FrameWantedError(ValueError):
    """Raised where the first feature frame would be built."""


@pytest.fixture
def framed(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The sessions of each feature frame asked for; asking stops the run."""
    asked: list[list[str]] = []

    def build(sessions: Sequence[Path], *_args: object, **_kwargs: object) -> pd.DataFrame:
        asked.append([Path(session).name for session in sessions])
        raise _FrameWantedError("stopped before training")

    for module in (training_inputs, training_entry, refit_behavior_models):
        monkeypatch.setattr(module, "build_feature_frame", build)
    return asked


def _run(entry: Entry, tmp_path: Path, config: Path, *extra: str) -> int:
    try:
        return entry(tmp_path, config, extra)
    except _FrameWantedError:
        return 1  # the refit lets a frame-build error propagate


@every_entry
def test_discovery_across_a_labelled_boundary_is_refused_before_any_frame(
    entry: Entry,
    tmp_path: Path,
    config_path: Path,
    framed: list[list[str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _record(tmp_path, *OLD, *NEW)
    _labels(tmp_path, (BUILD, BUILD_DAY))

    assert _run(entry, tmp_path, config_path) != 0

    said = capsys.readouterr().err
    assert framed == []
    assert CORPUS_SPANS_BOUNDARY in said
    assert f"{BUILD} ({BUILD_DAY}, labelled_events.yaml" in said
    assert f"{len(OLD)} before it (e.g. {OLD[-1]})" in said
    assert f"{len(NEW)} from it on (e.g. {NEW[0]})" in said
    assert "--since-boundary" in said


@every_entry
def test_an_explicit_mixed_list_is_refused_not_filtered(
    entry: Entry,
    tmp_path: Path,
    config_path: Path,
    framed: list[list[str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    sessions = _record(tmp_path, *OLD, *NEW)
    _labels(tmp_path, (BUILD, BUILD_DAY))

    assert _run(entry, tmp_path, config_path, str(sessions[0]), str(sessions[-1])) != 0

    assert framed == []
    assert CORPUS_SPANS_BOUNDARY in capsys.readouterr().err


@every_entry
@pytest.mark.parametrize("side", [OLD, NEW], ids=["before", "after"])
def test_a_corpus_on_either_side_reaches_the_frame(
    entry: Entry,
    side: tuple[str, ...],
    tmp_path: Path,
    config_path: Path,
    framed: list[list[str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _record(tmp_path, *side)
    _labels(tmp_path, (BUILD, BUILD_DAY))

    _run(entry, tmp_path, config_path)

    assert framed and set(framed[0]) <= set(side)
    assert CORPUS_SPANS_BOUNDARY not in capsys.readouterr().err


@every_entry
def test_a_vehicle_without_a_labelled_boundary_trains_on_everything(
    entry: Entry, tmp_path: Path, config_path: Path, framed: list[list[str]]
) -> None:
    """A ledger boundary alone (every flash records one) never refuses."""
    _record(tmp_path, *OLD, *NEW)
    _ledger(tmp_path, date(2026, 6, 1))

    _run(entry, tmp_path, config_path)

    # Holdouts leave the training frame, so the first frame is not every session,
    # but it has both sides.
    assert framed
    assert set(framed[0]) & set(OLD) and set(framed[0]) & set(NEW)


@every_entry
def test_since_boundary_leaves_only_the_current_side(
    entry: Entry, tmp_path: Path, config_path: Path, framed: list[list[str]]
) -> None:
    _record(tmp_path, *OLD, *NEW)
    _labels(tmp_path, (BUILD, BUILD_DAY))

    _run(entry, tmp_path, config_path, "--since-boundary")

    assert framed and set(framed[0]) <= set(NEW)


@pytest.mark.parametrize(
    ("name", "flag"),
    [
        ("retrain", "--calibration-sessions"),
        ("retrain", "--evaluation-sessions"),
        ("train_lstm", "--calibration-sessions"),
        ("train_lstm", "--evaluate"),
        ("train_anomaly_model", "--evaluate"),
        ("sequence_bakeoff", "--calibration-sessions"),
        ("sequence_bakeoff", "--evaluate"),
    ],
)
def test_a_held_out_session_from_the_other_side_is_refused(
    name: str,
    flag: str,
    tmp_path: Path,
    config_path: Path,
    framed: list[list[str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--since-boundary`` narrows the training pool, never a named holdout."""
    old = _record(tmp_path, *OLD, *NEW)[0]
    _labels(tmp_path, (BUILD, BUILD_DAY))

    assert _run(ENTRIES[name], tmp_path, config_path, "--since-boundary", flag, str(old)) != 0

    assert framed == []
    assert f"1 before it (e.g. {old.name})" in capsys.readouterr().err


def test_every_training_job_runs_a_covered_script(
    tmp_path: Path, config: CanaryConfig, config_path: Path
) -> None:
    """Dashboard, MCP and scheduled jobs start these scripts, so the refusal is
    theirs too; ``since_boundary`` is how a job answers it."""
    controller = JobController(
        config=config, repo_root=tmp_path, config_path=config_path, jobs_dir=tmp_path / "jobs"
    )
    for kind in ("retrain_if", "retrain_lstm", "retrain_tcn", "retrain_all"):
        command = controller._build_command(kind, {"all": True})  # noqa: SLF001
        assert Path(command[1]).stem in ENTRIES, kind
        assert "--since-boundary" not in command, kind
    for kind in ("retrain_if", "retrain_all", "refit_behavior_models"):
        command = controller._build_command(  # noqa: SLF001
            kind, {"days": 30, "since_boundary": True}
        )
        assert Path(command[1]).stem in ENTRIES, kind
        assert "--since-boundary" in command and "--days" in command, kind


# ---------------------------------------------------------------------------
# The shared entries: no caller can skip it
# ---------------------------------------------------------------------------


def test_the_library_entries_refuse_without_a_script(tmp_path: Path, config: CanaryConfig) -> None:
    sessions = _record(tmp_path, OLD[0], NEW[0])
    old, new = sessions
    _labels(tmp_path, (BUILD, BUILD_DAY))
    out = tmp_path / "out"

    calls: list[Callable[[], object]] = [
        lambda: training_entry.train_isolation_forest(sessions, config, out),
        lambda: training_entry.train_isolation_forest(
            [new], config, out, calibration_sessions=[old]
        ),
        lambda: training_entry.train_isolation_forest(
            [new], config, out, evaluation_sessions=[old]
        ),
        lambda: training_entry.train_sequence_detector(
            training_entry.SEQUENCE_BACKBONES["lstm"], sessions, config, out
        ),
        lambda: holdout_by_drive([new], config=config, evaluation=[old]),
        lambda: retrain_holdouts([new], config=config, calibration_sessions=[old]),
    ]
    for call in calls:
        with pytest.raises(CorpusBoundaryError) as refused:
            call()
        assert refused.value.reason == CORPUS_SPANS_BOUNDARY
    assert not out.exists()


def _frame(*names: str) -> pd.DataFrame:
    stamps = [pd.Timestamp(datetime.strptime(name, "%Y-%m-%dT%H%M%S"), tz="UTC") for name in names]
    return pd.DataFrame({"session": list(names), "timestamp": stamps})


def test_refit_all_refuses_a_frame_from_both_sides() -> None:
    boundary = CorpusBoundary(
        BUILD, "A build", datetime(2026, 6, 1, tzinfo=UTC), Path("labelled_events.yaml")
    )
    with pytest.raises(CorpusBoundaryError, match="refit the behavior models"):
        refit_all([], _frame(OLD[0], NEW[0]), boundaries=[boundary])
    for side in (OLD, NEW):
        assert refit_all([], _frame(*side), boundaries=[boundary])[1] == []


# ---------------------------------------------------------------------------
# Which side a session is on
# ---------------------------------------------------------------------------


def _boundary(day: str, name: str = BUILD) -> CorpusBoundary:
    at = datetime.fromisoformat(day).replace(tzinfo=UTC)
    return CorpusBoundary(name, "A build", at, Path("labelled_events.yaml"))


def test_a_session_recorded_across_the_boundary_is_refused_alone() -> None:
    span = (datetime(2026, 5, 31, 23, 50, tzinfo=UTC), datetime(2026, 6, 1, 0, 10, tzinfo=UTC))
    with pytest.raises(CorpusBoundaryError, match="1 recorded across it"):
        refuse_spans_across_boundary({"only": span}, [_boundary(BUILD_DAY)], purpose="train")


def test_a_stored_session_that_runs_across_the_boundary_is_refused_alone(
    tmp_path: Path, config: CanaryConfig
) -> None:
    """Dated by its last sample as well as its first: the engine changed inside it."""
    _labels(tmp_path, (BUILD, BUILD_DAY))
    crossing = write_obd_session(
        tmp_path / "sessions",
        "2026-05-31T235958",
        rows=5,
        start_epoch=datetime(2026, 5, 31, 23, 59, 58, tzinfo=UTC).timestamp(),
    )
    with pytest.raises(CorpusBoundaryError, match="1 recorded across it"):
        refuse_corpus_across_boundary([crossing], config, purpose="train")


def test_the_boundary_moment_itself_is_the_new_side() -> None:
    at = datetime(2026, 6, 1, tzinfo=UTC)
    later = datetime(2026, 6, 9, tzinfo=UTC)
    refuse_spans_across_boundary(
        {"a": (at, at), "b": (later, later)}, [_boundary(BUILD_DAY)], purpose="train"
    )


def test_every_crossed_boundary_is_named() -> None:
    def day(month: int) -> tuple[datetime, datetime]:
        moment = datetime(2026, month, 15, tzinfo=UTC)
        return moment, moment

    boundaries = [_boundary("2026-09-01", "second"), _boundary(BUILD_DAY, "first")]
    with pytest.raises(CorpusBoundaryError) as refused:
        refuse_spans_across_boundary(
            {"may": day(5), "july": day(7), "october": day(10)}, boundaries, purpose="train"
        )
    assert "first (2026-06-01" in refused.value.detail
    assert "second (2026-09-01" in refused.value.detail
    # Two of the three sit on one side of the second boundary.
    refuse_spans_across_boundary({"may": day(5)}, boundaries, purpose="train")


def test_a_session_is_dated_by_its_data_not_its_name(tmp_path: Path, config: CanaryConfig) -> None:
    """A directory named before the boundary by an unset clock, holding data
    from after it (E01.6), is on the new side."""
    _labels(tmp_path, (BUILD, BUILD_DAY))
    misnamed = write_obd_session(
        tmp_path / "sessions",
        "2026-05-31T235000",
        rows=5,
        start_epoch=datetime(2026, 6, 1, 7, tzinfo=UTC).timestamp(),
    )
    refuse_corpus_across_boundary([misnamed, *_record(tmp_path, NEW[0])], config, purpose="train")


def test_an_undated_session_is_on_no_side_and_is_named(
    tmp_path: Path, config: CanaryConfig, caplog: pytest.LogCaptureFixture
) -> None:
    """The era resolver gives a session it cannot date no era; it neither
    refuses a corpus nor passes unmentioned."""
    _labels(tmp_path, (BUILD, BUILD_DAY))
    undated = tmp_path / "sessions" / "manual-import"
    undated.mkdir(parents=True)
    with caplog.at_level(logging.WARNING):
        refuse_corpus_across_boundary([undated, *_record(tmp_path, *NEW)], config, purpose="train")
    assert "manual-import" in caplog.text


# ---------------------------------------------------------------------------
# --since-boundary: the latest of the labelled events and the ledger
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "ledger", "kept"),
    [
        (None, date(2026, 5, 3), (*OLD[2:], *NEW)),
        (BUILD_DAY, None, NEW),
        # The Pi: its ledger holds an earlier pump change.
        (BUILD_DAY, date(2026, 5, 3), NEW),
        # A later ledger event is stricter than the label.
        (BUILD_DAY, date(2026, 6, 11), NEW[1:]),
    ],
    ids=["ledger-only", "labels-only", "both-label-later", "both-ledger-later"],
)
def test_since_boundary_uses_the_later_record(
    label: str | None,
    ledger: date | None,
    kept: tuple[str, ...],
    tmp_path: Path,
    config_path: Path,
    framed: list[list[str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _record(tmp_path, *OLD, *NEW)
    if label is not None:
        _labels(tmp_path, (BUILD, label))
    if ledger is not None:
        _ledger(tmp_path, ledger)

    _run(ENTRIES["train_anomaly_model"], tmp_path, config_path, "--since-boundary")

    assert framed == [list(kept)]
    assert f"keeps {len(kept)} of {len(OLD) + len(NEW)}" in capsys.readouterr().err


def test_since_boundary_with_no_boundary_anywhere_says_so(
    tmp_path: Path,
    config_path: Path,
    framed: list[list[str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _record(tmp_path, *OLD, *NEW)

    _run(ENTRIES["train_anomaly_model"], tmp_path, config_path, "--since-boundary")

    said = capsys.readouterr().err
    assert framed == [[*OLD, *NEW]]
    assert "--since-boundary has no boundary to apply" in said
    assert "labelled_events.yaml" in said and "vehicle_ledger.jsonl" in said


def test_the_boundary_readers_name_their_file(tmp_path: Path, config: CanaryConfig) -> None:
    assert labelled_boundaries(config) == []
    assert latest_corpus_boundary(config) is None
    _ledger(tmp_path, date(2026, 5, 3))
    latest = latest_corpus_boundary(config)
    assert latest is not None and latest.source.name == "vehicle_ledger.jsonl"
    assert labelled_boundaries(config) == []  # the ledger never refuses a corpus
    _labels(tmp_path, (BUILD, BUILD_DAY))
    latest = latest_corpus_boundary(config)
    assert latest is not None and latest.id == BUILD
