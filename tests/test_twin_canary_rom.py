"""The stored and the live twin on a session CANary's own ROM recorded (W12.E4).

The October 4 slice stands in for a drive on that ROM: its flash is the made-up CANary ROM
of ``tests/canary_pair_builders.py``, kept in the ROM library, and the session holds the
``ram_tables.jsonl`` the daemon writes. The predictions are not judged here (the tables are
made up); which table each sample was given is.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from src.analysis.canary_program import programs_under
from src.analysis.ecu_program import flashed_window, program_view, with_ram_tables
from src.analysis.ram_tables import table_id
from src.analysis.rom_image import sha256_hex
from src.analysis.target_phi import TwinRefusalError, evaluate_session
from src.config import CanaryConfig
from src.control.rom_library import RomLibrary
from src.control.twin_identity import TwinResolver, session_last_read
from src.daemon.twin_live import LiveTwin, _InlineExecutor
from src.evidence import memory_ledger_for
from src.storage.ram_table_record import RAM_TABLE_RECORD
from src.vehicle.profiles import active_registry, profile_dir
from tests.builders import in_thread, scoped_config, write_slice_session
from tests.canary_pair_builders import RECIPE, Pair, made_up_pair
from tests.target_phi_builders import phi_session
from tests.twin_live_builders import CATALOG, lambda_live_records, live_drive
from tools.record_command_change import record as record_command_change

CHANGED_AT = datetime(2026, 10, 4, 21, 0, tzinfo=UTC)
OURS = RECIPE.calibration.calibration_id.value


@pytest.fixture(scope="module")
def pair(tmp_path_factory: pytest.TempPathFactory) -> Pair:
    return made_up_pair(tmp_path_factory.mktemp("data"))


@pytest.fixture(scope="module")
def windows(pair: Pair) -> tuple[bytes, bytes]:
    """The live window as flashed, and with every fuel target one count up."""
    seen = program_view(
        pair.canary, pair.rom_map, pair.kit.model, programs_under(pair.profile.parent)
    )
    flashed = flashed_window(pair.canary, seen)
    at = next(t.offset for t in RECIPE.receiver.tables if t.id == "fuel_targets")
    changed = bytearray(flashed)
    changed[at : at + 64] = bytes((v + 1) % 256 for v in changed[at : at + 64])
    assert with_ram_tables(pair.canary, seen, bytes(changed)) != pair.canary
    return flashed, bytes(changed)


@pytest.fixture
def config(tmp_path: Path, pair: Pair) -> CanaryConfig:
    """The vehicle flashed with the made-up CANary ROM, which its library holds."""
    base = scoped_config(tmp_path)
    daemon = base.daemon.model_copy(
        update={"afr_calibration": pair.profile / "afr_calibration.yaml"}
    )
    config = base.model_copy(update={"daemon": daemon})
    (pair.profile / "tune_revisions.yaml").write_text(
        "schema_version: 1\nrevisions:\n"
        "  - {revision: C-1, flashed_at: 2026-10-01T00:00:00Z, "
        f"calibration_id: {OURS}, image_sha256: {sha256_hex(pair.canary)}}}\n"
    )
    library = RomLibrary(
        daemon.rom_library_dir,
        profile_dir=profile_dir(config),
        registry=lambda: active_registry(config),
    )
    library.add_upload(pair.canary, "ours.bin")
    return config


def _row(event: str, at: datetime, window: bytes | None, flashed: bytes) -> str:
    row = {
        "at": at.isoformat(),
        "event": event,
        "table_id": None if window is None else table_id(window),
        "flashed_table_id": table_id(flashed),
        "table_hex": None if window is None else window.hex(),
    }
    return json.dumps(row) + "\n"


BEGAN = datetime(2026, 10, 4, 20, 46, tzinfo=UTC)


@pytest.fixture
def session(config: CanaryConfig) -> Path:
    return write_slice_session(config)


def _brain_job(
    config: CanaryConfig, session: Path, tmp_path: Path
) -> tuple[dict[str, Any], list[Any]]:
    """The job's result, and the evidence it put in the ledger."""
    summary = in_thread(
        "twin_session_evaluation",
        {"session": session.name},
        config,
        job_id="t",
        results_dir=tmp_path / "results",
    )
    out = json.loads((tmp_path / "results" / summary["result_file"]).read_text())
    ledger = memory_ledger_for(config)
    minted = [ledger.get(name) for each in out["evaluations"] for name in [each["evidence_id"]]]
    return out, minted


def test_the_brain_job_gives_each_stretch_the_table_that_ran(
    config: CanaryConfig, session: Path, windows: tuple[bytes, bytes], tmp_path: Path
) -> None:
    flashed, changed = windows
    (session / RAM_TABLE_RECORD).write_text(
        _row("running", BEGAN, flashed, flashed) + _row("applied", CHANGED_AT, changed, flashed)
    )
    out, minted = _brain_job(config, session, tmp_path)
    assert [s["ram_tables"]["table_id"] for s in out["segments"]] == [
        table_id(flashed),
        table_id(changed),
    ]
    assert out["program_id"] == f"nissan-{OURS}"
    # One evaluation per stretch, on the image's one table: no slot is asked for or tried.
    assert len(out["evaluations"]) == 2 and out["refusals"] == []
    # Each is credited to the tune that ran, never the flashed one for the other's data.
    names = ["C-1", f"C-1+{table_id(changed)}"]
    assert [s["calibration"] for s in out["segments"]] == names
    assert [record.vehicle.calibration for record in minted] == names
    assert [record.labels.get("ram_tables") for record in minted] == [None, table_id(changed)]

    resolver = TwinResolver(config)
    first, second = resolver.segments(session, first_read=None, until=session_last_read(session))
    before, after = (resolver.table(s.identity, None) for s in (first, second))
    assert (before.ram_table_id, after.ram_table_id) == (None, table_id(changed))
    assert after.cells == tuple(tuple((v + 1) % 256 for v in row) for row in before.cells)
    assert before.image_sha256 == after.image_sha256 and before.slot is after.slot is None
    assert "ram_tables" not in before.provenance()


def test_a_stop_before_the_data_adds_nothing(
    config: CanaryConfig, session: Path, windows: tuple[bytes, bytes], tmp_path: Path
) -> None:
    """The key was turned off before this session: the daemon writes the stop, and the read
    after it, into the session it finds itself in, with the key-off time."""
    flashed, _changed = windows
    ended = BEGAN - timedelta(hours=1)
    (session / RAM_TABLE_RECORD).write_text(
        _row("stopped", ended, None, flashed) + _row("read", ended, flashed, flashed)
    )
    out, minted = _brain_job(config, session, tmp_path)
    assert len(out["segments"]) == len(out["evaluations"]) == len(minted) == 1
    assert out["refusals"] == [] and len(out["investigations"]) == 1
    assert minted[0].vehicle.calibration == out["calibration"] == "C-1"


def test_a_change_that_broke_off_on_uprevs_rom_is_not_the_flashed_table(
    windows: tuple[bytes, bytes], tmp_path: Path
) -> None:
    """Until the ECM restarts, which loads the flashed one. The dev vehicle's own history."""
    config = scoped_config(tmp_path)
    session = write_slice_session(config)
    slot = TwinResolver(config).definition.map_identity.default_slot.slot
    broke_off = _row("running", BEGAN, windows[0], windows[0]) + _row(
        "unknown", BEGAN + timedelta(seconds=10), None, windows[0]
    )
    (session / RAM_TABLE_RECORD).write_text(
        broke_off + _row("stopped", CHANGED_AT, None, windows[0])
    )
    resolver = TwinResolver(config)
    segments = resolver.segments(session, first_read=None, until=session_last_read(session))
    flashed = segments[0].identity.calibration
    assert flashed is not None
    assert [s.identity.tune for s in segments] == [flashed, None, flashed]
    assert resolver.table(segments[0].identity, slot) == resolver.table(segments[2].identity, slot)
    with pytest.raises(TwinRefusalError) as refused:
        resolver.table(segments[1].identity, slot)
    assert refused.value.reason == "ram_tables_unknown"


def test_a_refusal_for_tables_nobody_knows_names_no_tune(
    config: CanaryConfig, session: Path, windows: tuple[bytes, bytes], tmp_path: Path
) -> None:
    (session / RAM_TABLE_RECORD).write_text(_row("unknown", BEGAN, None, windows[0]))
    out, _minted = _brain_job(config, session, tmp_path)
    assert out["evaluations"] == [] and out["calibration"] is None
    ledger = memory_ledger_for(config)
    refused = [ledger.get(r["id"]) for r in out["refusals"]]
    assert refused and {r["reason"] for r in out["refusals"]} == {"ram_tables_unknown"}
    assert [r.vehicle.calibration for r in refused if r is not None] == [None] * len(refused)


@pytest.mark.parametrize(
    ("events", "reason"),
    [
        ((), "ram_tables_unrecorded"),
        (("unknown",), "ram_tables_unknown"),
        (("stopped",), "ram_tables_unknown"),
    ],
)
def test_a_session_that_does_not_say_what_ran_is_withheld_by_name(
    config: CanaryConfig,
    session: Path,
    windows: tuple[bytes, bytes],
    events: tuple[str, ...],
    reason: str,
) -> None:
    if events:
        rows = "".join(_row(e, BEGAN, None, windows[0]) for e in events)
        (session / RAM_TABLE_RECORD).write_text(rows)
    resolver = TwinResolver(config)
    segments = resolver.segments(session, first_read=None, until=session_last_read(session))
    with pytest.raises(TwinRefusalError) as refused:
        resolver.table(segments[-1].identity, None)
    assert refused.value.reason == reason


FLASHED_THEN_CHANGED = pd.Timestamp("2026-10-04T21:00:38Z")


def _two_commands() -> pd.DataFrame:
    """A command with its inputs at 30 s and another at 45 s, without UpRev's state."""
    first, later = phi_session(end=100.0), phi_session(t=45.0, end=100.0)
    frame = pd.concat([first, later[later["channel"].str.startswith("mem:")]])
    uprev = ("mem:ECM_UPREV_MAGIC", "mem:ECM_ACTIVE_MAP", "mem:ECM_UPREV_MAP_SELECTOR")
    frame = frame[~frame["channel"].isin(uprev)]
    return frame.sort_values("timestamp", kind="stable").reset_index(drop=True)


@pytest.mark.parametrize("tick_s", [1.0, 35.0])
def test_the_live_twin_follows_a_change_as_the_stored_one_does(
    config: CanaryConfig, windows: tuple[bytes, bytes], tmp_path: Path, tick_s: float
) -> None:
    """The daemon appends the row mid-session; the next batch is resolved again from it,
    and each command is decided on the table that ran, as the stored evaluator does. The
    second command is well before the routine re-check, and with the longer tick it is in
    one batch with the change."""
    flashed, changed = windows
    session = tmp_path / "_capture-twin-2026-10-04T210000"
    session.mkdir()
    record = session / RAM_TABLE_RECORD
    record.write_text(_row("running", BEGAN, flashed, flashed))
    frame = _two_commands()
    resolver = TwinResolver(config)
    seen: list[tuple[int | None, dict[str, Any]]] = []
    twin = LiveTwin(
        resolver=lambda: resolver,
        recorder=None,
        did_map=CATALOG,
        catalog=CATALOG,
        session=session.name,
        executor=_InlineExecutor(),
        on_records=lambda _segment, slot, records: seen.extend((slot, r) for r in records),
    )
    twin.tick(session=session.name, vehicle_state=None, session_dir=session)

    def feed() -> Iterator[Any]:
        noted = False
        for each in lambda_live_records(frame):
            if not noted and each.timestamp >= FLASHED_THEN_CHANGED:
                noted = True
                with record.open("a") as handle:
                    at = FLASHED_THEN_CHANGED.to_pydatetime()
                    handle.write(_row("applied", at, changed, flashed))
            yield each

    live_drive(twin, feed(), session=session.name, tick_s=tick_s)
    segments = resolver.segments(session, first_read=BEGAN.timestamp())
    assert [s.identity.ran and s.identity.ran.table_id for s in segments] == [
        table_id(flashed),
        table_id(changed),
    ]
    stored = [
        record
        for s in segments
        for record in evaluate_session(
            frame,
            resolver.definition,
            resolver.table(s.identity, None),
            definition_sha256=resolver.definition_sha256,
            window=s.window(),
        )["records"]
    ]
    assert [slot for slot, _ in seen] == [None, None]
    assert [r for _, r in seen] == stored
    ran = [r["provenance"].get("ram_tables") for _, r in seen]
    assert ran == [None, table_id(changed)]
    words = [r["predicted_word"] for _, r in seen]
    assert None not in words and words[0] != words[1]


def test_a_command_change_is_worked_out_between_two_of_our_roms(
    config: CanaryConfig, pair: Pair, tmp_path: Path
) -> None:
    home = RECIPE.homes["fuel_targets"][0]
    other = bytearray(pair.canary)
    other[home + 31] = (other[home + 31] + 1) % 256  # row 3, the full-pedal column
    for name, image in (("base", pair.canary), ("target", bytes(other))):
        (tmp_path / f"{name}.bin").write_bytes(image)
    rows = record_command_change(
        config,
        base=str(tmp_path / "base.bin"),
        target=str(tmp_path / "target.bin"),
        regions=["override:3-3"],
    )
    assert rows and not any(r["what_if"]["not_reproduced"] for r in rows)
    moved = [
        p
        for r in rows
        for p in r["what_if"]["points"]
        if p["before"] is not None and p["before"]["value"] != p["after"]["value"]
    ]
    assert moved
