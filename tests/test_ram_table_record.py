"""What a session records about tables changed in RAM, and the tune's name then (W12.E4)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

import scripts.evaluate_behavior_models as evaluate_cli
from src.analysis import ram_tables as rt
from src.analysis.change_evaluation import read_session_samples
from src.analysis.detector_evaluation_plan import plan_drives
from src.analysis.detector_evaluation_run import plan_scoring_tasks
from src.analysis.tuning_digest import _previous_capture
from src.analysis.workbench import WorkbenchInputs, conditions_block, revision_boundaries
from src.control import ram_table_job
from src.control.ram_table_receiver import change_tables
from src.models.evaluation_corpus import (
    UNKNOWN_TUNE,
    drives_of_sessions,
    era_resolver,
    tunes_resolver,
)
from src.signals.afr import load_afr_calibration, target_map_refusal
from src.storage.ram_table_record import (
    NAMING_MIN_ENGINE_SECONDS,
    RAM_TABLE_RECORD,
    RanTables,
    TablesOverTime,
    is_mixed_tune,
    ran_tables,
    ran_with_the_engine,
    session_tune,
    vehicle_tables,
)
from src.vehicle.flash_history import active_flash_history
from src.vehicle.platforms import canary_calibration_ids
from src.vehicle.tune_revisions import (
    TuneRevision,
    TuneRevisionRegistry,
    resolve_session_revision,
)
from tests.configs import example_config
from tests.ram_table_truck_builders import APPROVED, SECOND, Truck, free_ecm
from tests.receiver_builders import LAYOUT
from tests.rom_fixtures import PROFILE
from tests.waits import HANG_GUARD_SECONDS

START = datetime(2027, 1, 5, 17, 0, tzinfo=UTC)
T0 = START.timestamp()
FLASHED, OTHER = "aaaa0001", "bbbb0002"
WINDOWS = {FLASHED: b"\x01" * 8, OTHER: b"\x02" * 8}


def row(event: str, seconds: float, table: str | None) -> dict[str, Any]:
    return {
        "at": (START + timedelta(seconds=seconds)).isoformat(),
        "event": event,
        "table_id": table,
        "flashed_table_id": FLASHED,
        "table_hex": None if table is None else WINDOWS[table].hex(),
    }


def record(path: Path, *rows: dict[str, Any] | str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str) else json.dumps(r) for r in rows]
    (path / RAM_TABLE_RECORD).write_text("".join(f"{line}\n" for line in lines))
    return path


def store(session: Path, *reads: tuple[float, float, float], channel: str = "RPM") -> Path:
    """Stored data: one read a second over each ``(first, last, value)``."""
    rows = [
        {
            "timestamp": START + timedelta(seconds=float(at)),
            "source": "obd",
            "channel": channel,
            "value_number": value,
        }
        for first, last, value in reads
        for at in range(int(first), int(last) + 1)
    ]
    session.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(session / "telemetry-00000.parquet")
    return session


def ours(_at: float) -> bool:
    """CANary's ROM: a stop alone does not say what ran next."""
    return False


def theirs(_at: float) -> bool:
    return True


def spans(session: Path, rule: Any = ours) -> list[tuple[float | None, float | None, str]]:
    def rel(t: float | None) -> float | None:
        return None if t is None else t - T0

    return [
        (rel(r.start), rel(r.end), r.state) for r in ran_tables(session, restart_loads_flash=rule)
    ]


def test_the_file_is_the_one_the_daemon_writes() -> None:
    assert RAM_TABLE_RECORD == ram_table_job.RAM_TABLES_LEDGER


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([], []),
        # A report of what already ran holds from the session's start.
        ([row("running", 30, FLASHED)], [(None, None, "flashed")]),
        # The first change says nothing of what ran before it.
        ([row("applied", 30, OTHER)], [(None, 30, "unknown"), (30, None, OTHER)]),
        (
            [row("running", 1, FLASHED), row("applied", 30, OTHER), row("restored", 90, FLASHED)],
            [(None, 30, "flashed"), (30, 90, OTHER), (90, None, "flashed")],
        ),
        # A change broke off, and nothing is known until the ECM is read again.
        (
            [row("running", 1, OTHER), row("unknown", 60, None), row("read", 80, FLASHED)],
            [(None, 60, OTHER), (60, 80, "unknown"), (80, None, "flashed")],
        ),
        # The end of an approval changes nothing in the ECM; the same tables again are one span.
        (
            [row("running", 1, OTHER), row("forgotten", 9, FLASHED), row("read", 20, OTHER)],
            [(None, None, OTHER)],
        ),
        # Written out of order.
        (
            [row("applied", 40, OTHER), row("running", 1, FLASHED)],
            [(None, 40, "flashed"), (40, None, OTHER)],
        ),
        # A torn line ends what was known.
        (
            [row("running", 5, FLASHED), '{"at": "2027'],
            [(None, 5, "flashed"), (5, None, "unknown")],
        ),
    ],
)
def test_the_newest_row_says_what_ran(tmp_path: Path, rows: list[Any], expected: list[Any]) -> None:
    assert spans(record(tmp_path, *rows)) == expected


def stopped(seconds: float) -> dict[str, Any]:
    return row("stopped", seconds, None) | {"flashed_table_id": None}


@pytest.mark.parametrize(
    ("rows", "ours_ran", "theirs_ran"),
    [
        # A stop with no read after it: only a ROM nobody reads again is taken as flashed.
        ([row("running", 1, OTHER), stopped(60)], [OTHER, "unknown"], [OTHER, "flashed"]),
        ([stopped(0)], ["unknown"], ["flashed"]),
        # The read is dated back to the stop, so nothing is left unknown.
        (
            [row("running", 1, OTHER), stopped(60), row("read", 60, FLASHED)],
            *[[OTHER, "flashed"]] * 2,
        ),
        # Frames were lost and the ECM never stopped.
        ([row("running", 1, OTHER), stopped(60), row("read", 60, OTHER)], *[[OTHER]] * 2),
        # A broken-off change stays unknown until the ECM restarts.
        (
            [row("running", 1, FLASHED), row("unknown", 30, None), stopped(60)],
            ["flashed", "unknown"],
            ["flashed", "unknown", "flashed"],
        ),
    ],
)
def test_a_stop_means_the_flashed_tables_only_where_nothing_is_read_after_it(
    tmp_path: Path, rows: list[Any], ours_ran: list[str], theirs_ran: list[str]
) -> None:
    record(tmp_path, *rows)
    assert [state for *_, state in spans(tmp_path, ours)] == ours_ran
    assert [state for *_, state in spans(tmp_path, theirs)] == theirs_ran


def test_only_the_time_with_data_counts(tmp_path: Path) -> None:
    """A stop is written at the next key-on with the key-off time, so into a session it is
    not part of."""
    session = store(tmp_path / "s", (0, 100, 2000.0))
    record(session, stopped(-300), row("read", -300, FLASHED), row("applied", 40, OTHER))
    assert spans(session) == [(None, 40, "flashed"), (40, None, OTHER)]
    record(session, stopped(-300), row("read", -300, FLASHED), row("applied", -10, OTHER))
    assert spans(session) == [(None, None, OTHER)]
    record(session, row("running", 0, OTHER), stopped(100), row("read", 100, FLASHED))
    assert spans(session) == [(None, None, OTHER)]


def test_a_stretch_without_the_engine_does_not_count_and_any_other_does(tmp_path: Path) -> None:
    session = store(tmp_path / "s", (0, 60, 0.0), (61, 100, 2000.0), (101, 120, 0.0))

    def ran(*rows: Any) -> list[str]:
        record(session, *rows)
        return [r.state for r in ran_with_the_engine(session, restart_loads_flash=ours)]

    # With the key on, before the start; and after the engine stopped.
    assert ran(row("running", 0, FLASHED), row("applied", 50, OTHER)) == [OTHER]
    assert ran(row("running", 0, OTHER), stopped(110)) == [OTHER]
    assert ran(row("running", 0, OTHER), stopped(110), row("read", 110, FLASHED)) == [OTHER]
    # Two seconds with the engine running count: there is no allowance.
    assert ran(row("running", 0, FLASHED), row("applied", 63, OTHER)) == ["flashed", OTHER]
    assert ran(row("running", 0, OTHER), stopped(98)) == [OTHER, "unknown"]
    # A gap closes over what it held.
    away = (row("running", 0, OTHER), row("restored", 10, FLASHED), row("applied", 20, OTHER))
    (only,) = ran_with_the_engine(record(session, *away), restart_loads_flash=ours)
    assert (only.start, only.end, only.state) == (None, None, OTHER)
    # No rpm shows the engine running: nothing can be left out.
    parked = store(tmp_path / "parked", (0, 120, 0.0))
    record(parked, row("running", 0, FLASHED), row("applied", 50, OTHER))
    assert len(ran_with_the_engine(parked, restart_loads_flash=ours)) == 2


def test_a_session_without_a_record_says_nothing_and_reads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read(*_a: Any, **_k: Any) -> None:
        raise AssertionError("its data was read")

    monkeypatch.setattr("src.storage.ram_table_record._stored_span", read)
    monkeypatch.setattr("src.storage.ram_table_record.engine_running", read)
    assert ran_tables(tmp_path, restart_loads_flash=read) == []  # type: ignore[arg-type]
    assert session_tune("T-1", tmp_path, restart_loads_flash=ours) == "T-1"
    record(tmp_path, row("running", 1, OTHER))
    assert session_tune("T-1", tmp_path, restart_loads_flash=ours) == f"T-1+{OTHER}"


# --- the tune's name -------------------------------------------------------------------

OURS, *_OTHER_VERSIONS = sorted(canary_calibration_ids())


def registry_of(calibration_id: str) -> TuneRevisionRegistry:
    return TuneRevisionRegistry(
        revisions=[
            TuneRevision(
                revision="T-1",
                flashed_at=START - timedelta(days=1),
                calibration_id=calibration_id,
                image_sha256="0" * 64,
                k=20000,
            )
        ]
    )


REGISTRY = registry_of(OURS)


@pytest.mark.parametrize(
    ("rows", "name"),
    [
        ([row("running", 1, FLASHED)], "T-1"),
        ([row("running", 1, OTHER)], f"T-1+{OTHER}"),
        # The seconds before CANary loads the tune again do not name the session.
        ([row("running", 1, FLASHED), row("applied", 29, OTHER)], f"T-1+{OTHER}"),
        ([row("running", 1, FLASHED), row("applied", 40, OTHER)], "mixed"),
        ([row("running", 1, FLASHED), row("unknown", 5, None)], None),
        ([row("applied", 15, OTHER), row("unknown", 60, None)], None),
        ([row("applied", 15, OTHER)], f"T-1+{OTHER}"),
    ],
)
def test_a_sessions_tune_is_what_its_engine_ran_on(
    tmp_path: Path, rows: list[Any], name: str | None
) -> None:
    session = record(store(tmp_path / "_capture-x", (0, 120, 2000.0)), *rows)
    found = REGISTRY.for_session(session)
    resolved = resolve_session_revision(session, REGISTRY)
    if name is None:
        # Never the flashed tune, and the empty result says which kind it is.
        assert found is None and resolved == (None, "ram_tables_unknown", False)
        assert REGISTRY.at(START, session=session) is None
        return
    assert found is not None and resolved == (found.revision, "registry", False)
    if name == "mixed":
        assert is_mixed_tune(found.revision)
    else:
        assert found.revision == name and not is_mixed_tune(name)
    if name == "T-1":
        assert found is REGISTRY.revisions[0]
        return
    # What is on record of the flashed tune does not describe this one.
    assert (found.k, found.image_sha256, found.rom_file, found.fingerprint) == (None,) * 4
    refusal = target_map_refusal(
        load_afr_calibration(PROFILE / "afr_calibration.yaml"), found.revision
    )
    assert refusal is not None and found.revision in refusal


def test_only_time_with_the_engine_running_counts(tmp_path: Path) -> None:
    least = int(NAMING_MIN_ENGINE_SECONDS)
    rows = (row("running", 1, FLASHED), row("applied", 60, OTHER))
    idle = record(store(tmp_path / "a", (0, 60, 0.0), (61, 200, 2000.0)), *rows)
    assert session_tune("T", idle, restart_loads_flash=ours) == f"T+{OTHER}"
    short = record(store(tmp_path / "b", (0, 60, 0.0), (61, 60 + least // 2, 2000.0)), *rows)
    assert session_tune("T", short, restart_loads_flash=ours) == f"T+{OTHER}"
    # No rpm stored: all of the time counts.
    bare = record(store(tmp_path / "c", (0, 200, 1.0), channel="COOLANT_TEMP"), *rows)
    name = session_tune("T", bare, restart_loads_flash=ours)
    assert name is not None and is_mixed_tune(name)


def test_a_named_revision_is_renamed_too(tmp_path: Path) -> None:
    session = record(tmp_path / "s", row("running", 1, OTHER))
    (session / "capture_profile.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "profile": "tuning",
                "started_at": START.isoformat(),
                "tune_revision": "T-1",
                "profile_snapshot": {},
            }
        )
    )
    assert resolve_session_revision(session, None)[0] == f"T-1+{OTHER}"


@pytest.mark.parametrize(("calibration", "tune"), [(OURS, None), ("1ZS44A00000", "T-1")])
def test_a_broken_off_change_ends_with_a_restart_only_on_a_rom_nobody_reads(
    tmp_path: Path, calibration: str, tune: str | None
) -> None:
    registry = registry_of(calibration)
    session = record(store(tmp_path / "s", (0, 120, 2000.0)), stopped(0))
    assert resolve_session_revision(session, registry)[0] == tune
    record(session, row("running", 0, FLASHED), row("unknown", 5, None))
    assert resolve_session_revision(session, registry)[0] is None


# --- where sessions are pooled or compared ----------------------------------------------


def _mixed(root: Path, name: str, change: float) -> Path:
    session = store(root / name, (0, 200, 2000.0))
    return record(session, row("running", 0, FLASHED), row("applied", change, OTHER))


def test_no_two_mixed_or_unknown_sessions_are_one_tune(tmp_path: Path) -> None:
    a, b = _mixed(tmp_path, "a", 60), _mixed(tmp_path, "b", 61)
    c, d = (
        record(store(tmp_path / n, (0, 200, 2000.0)), row("unknown", 0, None)) for n in ("c", "d")
    )
    names = [resolve_session_revision(s, REGISTRY)[0] for s in (a, b)]
    assert None not in names and len(set(names)) == 2
    inputs = WorkbenchInputs(
        bindings_path=Path("data/bindings.yaml"),
        dids_path=Path("data/dids.yaml"),
        registry=REGISTRY,
    )
    assert conditions_block([c, d], inputs)["mixed_revisions"] is True
    assert conditions_block([c], inputs)["mixed_revisions"] is False


def _plan(session: Path, tmp_path: Path, trained: tuple[str, ...] = ()) -> Any:
    registry = tmp_path / "tune_revisions.yaml"
    registry.write_text(
        "schema_version: 1\nrevisions:\n  - {revision: T-1, "
        f"flashed_at: 2027-01-04T00:00:00Z, calibration_id: {OURS}}}\n"
    )
    labels = tmp_path / "labels.yaml"
    labels.write_text("schema_version: 1\nevents: []\n")
    request = SimpleNamespace(
        config=example_config(),
        sessions_roots=[session.parent],
        sessions=[session],
        tune_revisions_path=registry,
        labels_path=labels,
        since=None,
        until=None,
        fit_sessions=(),
        calibration_sessions=(),
    )
    seen = {name: {"isolation_forest": "training"} for name in trained}
    prepared = SimpleNamespace(seen=seen, trained_if=None, trained_seq=None, reference=None)
    return plan_drives(request, prepared)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("rows", "era"),
    [
        ([row("running", 0, FLASHED)], "T-1"),
        ([row("running", 0, OTHER)], f"T-1+{OTHER}"),
        ([row("unknown", 0, None)], None),
    ],
)
def test_a_detectors_era_is_the_tune_that_ran(
    tmp_path: Path, rows: list[Any], era: str | None
) -> None:
    """Folds and cross-era checks compare these."""
    session = record(store(tmp_path / "s" / "2027-01-05T170000", (0, 200, 2000.0)), *rows)
    (drive,) = drives_of_sessions(
        [session], era_of=era_resolver(REGISTRY), tunes_of=tunes_resolver(REGISTRY)
    )
    assert (drive.era and drive.era.tune_revision) == era
    assert (drive.straddles is None) == (era is not None)
    # The script's plan asks it of what it scores and of what a model trained on.
    plan = _plan(session, tmp_path)
    assert [d.era and d.era.tune_revision for d in plan.evaluation] == ([era] if era else [])
    trained = _plan(session, tmp_path, (session.name,)).training_eras
    assert {e.tune_revision for e in trained} == {era or UNKNOWN_TUNE}
    named = evaluate_cli._revision_of(REGISTRY, session.name, {}, {session.name: session})
    assert named == era
    dated = evaluate_cli._revision_of(
        REGISTRY, session.name, {session.name: START}, {session.name: session}
    )
    assert dated == era


@pytest.mark.parametrize(
    ("rows", "cross_era"),
    [([row("unknown", 0, None)], True), ([row("running", 0, FLASHED)], False)],
)
def test_a_detector_trained_on_an_unknown_tune_has_no_drive_of_its_era(
    tmp_path: Path, rows: list[Any], cross_era: bool
) -> None:
    trained_on = record(store(tmp_path / "s" / "2027-01-04T170000", (0, 200, 2000.0)), *rows)
    drive = store(tmp_path / "s" / "2027-01-05T170000", (90_000, 90_200, 2000.0))
    plan = _plan(drive, tmp_path, (trained_on.name,))
    assert [d.session_names for d in plan.evaluation] == [(drive.name,)]
    (task,) = plan_scoring_tasks(
        SimpleNamespace(shift_test=True, faults=(), injections_per_drive=0),  # type: ignore[arg-type]
        plan,
        SimpleNamespace(frames={drive.name: None}),  # type: ignore[arg-type]
        SimpleNamespace(frame_keys={drive.name: "k"}),  # type: ignore[arg-type]
    )
    assert task.shift is not cross_era


def test_a_drive_nobody_knows_the_tables_of_calibrates_no_change_detector(tmp_path: Path) -> None:
    session = store(tmp_path / "2027-01-05T170000", (0, 200, 2000.0))
    definition = SimpleNamespace(minuend=None)
    record(session, row("unknown", 0, None))
    samples = read_session_samples(session, definition, registry=REGISTRY)  # type: ignore[arg-type]
    assert samples.calibration is None
    assert samples.exclusion is not None and samples.exclusion.startswith("ram_tables_unknown")


def test_a_ram_change_is_a_boundary_inside_a_session(tmp_path: Path) -> None:
    session = _mixed(tmp_path, "a", 60)
    end = START + timedelta(seconds=200)
    (only,) = revision_boundaries(REGISTRY, session, end)
    changed = START + timedelta(seconds=60)
    assert only == {
        "revision": f"T-1+{OTHER}",
        "flashed_at": changed.isoformat(),
        "in_ram": True,
    }
    assert revision_boundaries(REGISTRY, session, changed - timedelta(seconds=1)) == []
    broke_off = record(
        store(tmp_path / "b", (0, 200, 2000.0)),
        row("running", 0, FLASHED),
        row("unknown", 60, None),
    )
    (only,) = revision_boundaries(REGISTRY, broke_off, end)
    assert only["revision"] == "unknown"


def test_the_seconds_before_the_tune_is_loaded_again_are_no_boundary(tmp_path: Path) -> None:
    """Nearly every drive on our ROM starts with them."""
    session = _mixed(tmp_path, "a", 8)
    assert resolve_session_revision(session, REGISTRY)[0] == f"T-1+{OTHER}"
    assert revision_boundaries(REGISTRY, session, START + timedelta(seconds=200)) == []
    inputs = WorkbenchInputs(
        bindings_path=Path("data/bindings.yaml"),
        dids_path=Path("data/dids.yaml"),
        registry=REGISTRY,
    )
    assert conditions_block([session], inputs)["mixed_revisions"] is False
    assert REGISTRY.revisions_at(_stamps(2, 9), session=session).tolist() == [
        "T-1",
        f"T-1+{OTHER}",
    ]


# --- the daemon's own rows --------------------------------------------------------------


@pytest.fixture
def truck(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Truck]:
    free_ecm()
    for name in "ab":
        (tmp_path / name).mkdir()
    truck = Truck(tmp_path)
    monkeypatch.setattr(ram_table_job, "_now", lambda: truck.now.isoformat())
    yield truck
    free_ecm()


def _drive(truck: Truck, image: str | None, *, rotates_after: float) -> tuple[str, str]:
    """Session ``a``, a fuel stop, and ``b`` from ``rotates_after`` the next key-on; the
    tune of each. ``image``: the change approved at the start."""
    began = truck.now
    truck.run(1)
    if image is not None:
        assert truck.approve(image)["outcome"] == "applied"
    truck.drive()
    truck.key_off(300)
    truck.run(rotates_after)
    turned = truck.now
    truck.session = "b"
    truck.run(5)
    truck.drive()
    for name, first, last in (("a", began, turned), ("b", turned, truck.now)):
        at = [(t - START).total_seconds() for t in (first, last)]
        store(truck.root / name, (at[0], at[1], 2200.0))
    tunes = [session_tune("T", truck.root / name, restart_loads_flash=ours) for name in ("a", "b")]
    assert None not in tunes
    return str(tunes[0]), str(tunes[1])


@pytest.mark.parametrize("rotates_after", [0.0, 1.2])
def test_a_fuel_stop_leaves_both_sessions_on_the_approved_tune(
    truck: Truck, rotates_after: float
) -> None:
    tunes = _drive(truck, "1" * 64, rotates_after=rotates_after)
    events = [r["event"] for r in truck.record("b" if rotates_after == 0 else "a")]
    assert "stopped" in events
    # The stop's own time is not in ``b``; ``a`` was stored through it, engine and all.
    assert tunes[1] == f"T+{rt.table_id(APPROVED)}"


@pytest.mark.parametrize("rotates_after", [0.0, 1.2])
def test_a_fuel_stop_on_the_flashed_tables_stays_the_flashed_tune(
    truck: Truck, rotates_after: float
) -> None:
    assert _drive(truck, None, rotates_after=rotates_after) == ("T", "T")
    rows = [r["event"] for r in truck.record("b")]
    assert rows == (["stopped", "read"] if rotates_after == 0 else ["running"])


def test_sessions_with_different_sets_of_tables_never_share_a_name(truck: Truck) -> None:
    """Each changes tables twice, long enough apart to be two tunes."""
    ids = [rt.table_id(w) for w in (APPROVED, _window(SECOND))]
    began = truck.now
    truck.run(1)
    truck.drive()
    truck.approve("1" * 64)
    truck.drive()
    truck.key_off(300)
    between = truck.now
    truck.session = "b"
    truck.run(5)
    truck.drive()
    truck.approve("2" * 64)
    truck.drive()
    for name, first, last in (("a", began, between), ("b", between, truck.now)):
        at = [(t - START).total_seconds() for t in (first, last)]
        store(truck.root / name, (at[0], at[1], 2200.0))
    states = [{r.state for r in ran_tables(truck.root / n, restart_loads_flash=ours)} for n in "ab"]
    assert states == [{"flashed", ids[0]}, {"flashed", *ids}]
    tunes = [session_tune("T", truck.root / n, restart_loads_flash=ours) for n in "ab"]
    assert None not in tunes and all(is_mixed_tune(str(t)) for t in tunes)
    assert tunes[0] != tunes[1]


def _break_off(truck: Truck, monkeypatch: pytest.MonkeyPatch) -> None:
    """The change lands and the line dies before CANary hears so."""
    target = truck.job.preview("1" * 64)["target_id"]

    def dies(*args: Any, **kwargs: Any) -> Any:
        change_tables(*args, **kwargs)
        raise OSError("the line died")

    with monkeypatch.context() as patched:
        patched.setattr(ram_table_job, "change_tables", dies)
        truck.job.start_apply("1" * 64, target)
        truck.job.join(HANG_GUARD_SECONDS)


def _next_session(truck: Truck) -> Path:
    """Session ``b`` from here, driven for a minute."""
    began = truck.now
    truck.session = "b"
    truck.run(5)
    truck.drive()
    at = [(t - START).total_seconds() for t in (began, truck.now)]
    return store(truck.root / "b", (at[0], at[1], 2200.0))


@pytest.mark.parametrize("our_rom", [True, False])
def test_a_session_after_a_change_that_broke_off_starts_out_unknown(
    truck: Truck, monkeypatch: pytest.MonkeyPatch, our_rom: bool
) -> None:
    truck.unasked = our_rom
    truck.run(1)
    truck.job.start_read()
    truck.job.join(HANG_GUARD_SECONDS)
    _break_off(truck, monkeypatch)
    truck.run(2)
    sent = truck.requests
    session = _next_session(truck)
    assert truck.bus.ecm.live == APPROVED  # and the flashed tune is what it must not be named
    assert [(r["event"], r["table_id"]) for r in truck.record("b")] == [("running", None)]
    assert session_tune("T", session, restart_loads_flash=ours if our_rom else theirs) is None
    assert truck.requests == sent  # nothing was asked of the ECM for it


@pytest.mark.parametrize("our_rom", [True, False])
def test_a_change_from_before_the_daemon_started_is_not_taken_to_run_still(
    truck: Truck, our_rom: bool
) -> None:
    """The ECM may have restarted with nobody listening. Ours is read, and that settles it."""
    truck.unasked = our_rom
    truck.run(1)
    truck.job.start_read()
    truck.job.join(HANG_GUARD_SECONDS)
    assert truck.approve("1" * 64)["outcome"] == "applied"
    truck.drive()
    truck.boot_canary()
    sent = truck.requests
    session = _next_session(truck)
    assert truck.bus.ecm.live == APPROVED
    tune = session_tune("T", session, restart_loads_flash=ours if our_rom else theirs)
    assert tune == (f"T+{rt.table_id(APPROVED)}" if our_rom else None)
    # The vehicle's own record says so too, from here on.
    rule = ours if our_rom else theirs
    held = vehicle_tables(truck.root / RAM_TABLE_RECORD, restart_loads_flash=rule)
    assert held.states[-1] == (rt.table_id(APPROVED) if our_rom else "unknown")
    if our_rom:
        return
    assert truck.requests == sent
    # Until the ECM restarts, which on this ROM loads the flashed tables.
    truck.key_off(60)
    truck.run(5)
    (truck.root / "c").mkdir()
    truck.session = "c"
    truck.run(5)
    assert session_tune("T", truck.root / "c", restart_loads_flash=theirs) == "T"


def test_a_session_waiting_for_the_first_read_is_not_taken_as_flashed(
    truck: Truck, monkeypatch: pytest.MonkeyPatch
) -> None:
    truck.run(1)
    assert truck.approve("1" * 64)["outcome"] == "applied"
    truck.boot_canary()

    def none_yet() -> Any:
        raise rt.RamTableRefusalError("no_calibration", "the ECM has not said its calibration id")

    known = truck.job._vehicle
    monkeypatch.setattr(truck.job, "_vehicle", none_yet)
    session = _next_session(truck)
    assert session_tune("T", session, restart_loads_flash=ours) is None
    # The read that comes at last says what has run since: the ECM never stopped.
    monkeypatch.setattr(truck.job, "_vehicle", known)
    truck.run(60)
    assert [r["event"] for r in truck.record("b")][:2] == ["running", "read"]
    assert session_tune("T", session, restart_loads_flash=ours) == f"T+{rt.table_id(APPROVED)}"
    assert spans(session) == [(None, None, rt.table_id(APPROVED))]


def test_a_session_on_flashed_tables_nobody_doubts_has_no_record(truck: Truck) -> None:
    truck.unasked = False
    assert not (truck.root / RAM_TABLE_RECORD).exists()
    _next_session(truck)
    assert not (truck.root / "b" / RAM_TABLE_RECORD).exists()  # never recorded
    truck.job.start_read()
    truck.job.join(HANG_GUARD_SECONDS)
    truck.boot_canary()
    (truck.root / "c").mkdir()
    truck.session = "c"
    truck.run(5)
    assert not (truck.root / "c" / RAM_TABLE_RECORD).exists()  # last read as flashed


def _window(image: bytes) -> bytes:
    return rt.flashed_table(image, LAYOUT)


def test_a_tuning_digest_compares_no_mixed_session_with_an_earlier_one(tmp_path: Path) -> None:
    names = ("_capture-tuning-2027-01-05T170000", "_capture-tuning-2027-01-05T180000")
    first, later = _mixed(tmp_path, names[0], 60), _mixed(tmp_path, names[1], 61)
    for session in (first, later):
        (session / "capture_profile.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "profile": "tuning",
                    "started_at": START.isoformat(),
                    "tune_revision": "T-1",
                    "profile_snapshot": {},
                }
            )
        )

    def previous(revision: str | None) -> Path | None:
        return _previous_capture(later, profile="tuning", revision=revision, revisions=REGISTRY)

    assert previous(resolve_session_revision(later, REGISTRY)[0]) is None
    assert previous(resolve_session_revision(first, REGISTRY)[0]) == first  # it can match


# --- by the moment ----------------------------------------------------------------------


@pytest.mark.parametrize("count", [0, 3, 300])
def test_many_changes_are_looked_up_by_time(count: int) -> None:
    tables = [FLASHED, OTHER, None]
    held = [
        RanTables(None if i == 0 else T0 + i, T0 + i + 1, tables[i % 3], FLASHED, b"", i % 3 != 2)
        for i in range(count)
    ]
    ran = TablesOverTime.of(held)
    stamps = _stamps(*(i / 2 for i in range(700)))
    named = ran.rename(pd.Series(["T"] * 700, dtype=object), stamps).tolist()
    each = ["T", f"T+{OTHER}", None]
    last = max(count - 1, 0)
    assert named == [each[min(i // 2, last) % 3] if count else "T" for i in range(700)]
    assert ran.states.dtype == object and b"" not in ran.states.tolist()  # no windows


def _stamps(*seconds: float) -> pd.Series:
    return pd.Series([START + timedelta(seconds=s) for s in seconds])


def test_each_row_is_named_for_the_tables_that_ran_then(tmp_path: Path) -> None:
    session = record(tmp_path, row("running", 1, FLASHED), row("applied", 30, OTHER))
    stamps = _stamps(0, 29.9, 30, 500)
    named = REGISTRY.revisions_at(stamps, session=session)
    assert named.tolist() == ["T-1", "T-1", f"T-1+{OTHER}", f"T-1+{OTHER}"]
    assert REGISTRY.revisions_at(stamps).tolist() == ["T-1"] * 4


def test_the_derived_target_does_not_use_the_flashed_map_for_ram_tables(tmp_path: Path) -> None:
    """The daemon's own flash history, from the vehicle's record of its changes. That
    record holds no "running" rows: before its first row nothing had been changed."""
    config = example_config()
    state = tmp_path / "state"
    registry = tmp_path / "profile"
    registry.mkdir()
    (registry / "tune_revisions.yaml").write_text(
        "schema_version: 1\nrevisions:\n  - {revision: T-1, "
        f"flashed_at: 2027-01-04T00:00:00Z, calibration_id: {OURS}}}\n"
    )
    config = config.model_copy(
        update={
            "daemon": config.daemon.model_copy(
                update={
                    "afr_calibration": registry / "afr_calibration.yaml",
                    "calibration_dir": tmp_path / "operational",
                    "flash_jobs_dir": state,
                }
            )
        }
    )
    stamps = _stamps(0, 31, 91)
    assert active_flash_history(config).revisions_at(stamps).tolist() == ["T-1"] * 3
    record(state, row("applied", 30, OTHER), row("restored", 90, FLASHED))
    held = vehicle_tables(state / RAM_TABLE_RECORD, restart_loads_flash=ours)
    assert held.states.tolist() == ["flashed", OTHER, "flashed"]
    assert active_flash_history(config).revisions_at(stamps).tolist() == [
        "T-1",
        f"T-1+{OTHER}",
        "T-1",
    ]
    record(state, row("applied", 30, OTHER), row("unknown", 90, None))
    assert active_flash_history(config).revisions_at(stamps).tolist() == [
        "T-1",
        f"T-1+{OTHER}",
        None,
    ]
