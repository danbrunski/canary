"""An analysis reads CANary's own ROM as it reads the UpRev tune it was built from (W12.E4).

The known answer: the same reads scored with either image give the same numbers. Then the
same check with one fuel-target cell changed, which has to show. The made-up pair holds no
ROM bytes; the ``slow`` runs use the operator's own images and skip without them.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from src.analysis.air_charge_twin import AirChargeCalibration
from src.analysis.canary_program import programs_under
from src.analysis.ecm_receiver import receiver_layout
from src.analysis.ecu_application import (
    ApplicationModelRefusalError,
    check_image,
    load_application_model,
)
from src.analysis.ecu_program import (
    FLASHED_TABLES_DIFFER,
    RAM_TABLES_CHANGED,
    RAM_TABLES_UNKNOWN,
    RAM_TABLES_UNRECORDED,
    ProgramView,
    RanTablesError,
    flashed_window,
    image_that_ran,
    map_in,
    program_view,
    session_image,
    with_ram_tables,
)
from src.analysis.fuel_comp_inputs import load_fuel_comp_declaration
from src.analysis.fuel_comp_rom import RevisionImageResolver
from src.analysis.operating_context import load_context_definition, resolve_context
from src.analysis.ram_tables import flashed_table, load_ram_tables, table_id
from src.analysis.rom_image import read_calibration_id, sha256_hex
from src.analysis.rom_trace import load_viewer_definition
from src.analysis.target_phi import (
    ResolvedTable,
    TwinRefusalError,
    evaluate_session,
    load_twin_definition,
    predict,
    resolve_table,
)
from src.analysis.twin_runner import (
    TwinRunnerRefusalError,
    _check_ran,
    resolve_image,
    run_twin,
)
from src.storage.ram_table_record import RAM_TABLE_RECORD, RanTables
from src.vehicle.tune_revisions import TuneRevision, TuneRevisionRegistry
from tests.canary_pair_builders import PLATFORM, RECIPE, Pair, made_up_pair, real_pair
from tests.target_phi_builders import NAMED_STATES, T0, phi_session

UPREV_STATE = ("mem:ECM_UPREV_MAGIC", "mem:ECM_ACTIVE_MAP", "mem:ECM_UPREV_MAP_SELECTOR")
FUEL_TARGETS = RECIPE.homes["fuel_targets"][0]


@pytest.fixture(scope="module")
def pair(tmp_path_factory: pytest.TempPathFactory) -> Pair:
    return made_up_pair(tmp_path_factory.mktemp("data"))


@pytest.fixture(scope="module")
def real() -> Pair:
    return real_pair()


@pytest.fixture(params=["pair", pytest.param("real", marks=pytest.mark.slow)])
def either(request: pytest.FixtureRequest) -> Pair:
    found: Pair = request.getfixturevalue(request.param)
    return found


def view(pair: Pair, image: bytes) -> ProgramView:
    return program_view(image, pair.rom_map, pair.kit.model, programs_under(pair.profile.parent))


def table(pair: Pair, image: bytes) -> ResolvedTable:
    seen = view(pair, image)
    definition, _ = load_twin_definition(pair.profile)
    return resolve_table(
        image,
        seen.rom_map,
        definition,
        viewer=load_viewer_definition(pair.profile),
        application_model=(seen.model, pair.kit.model_sha256),
        expected_sha256=sha256_hex(image),
        slot=seen.slot(1),
    )


def with_byte(image: bytes, at: int, step: int = 1) -> bytes:
    out = bytearray(image)
    out[at] = (out[at] + step) % 256
    return bytes(out)


# --- the program -----------------------------------------------------------------------


def test_our_rom_is_known_and_uprevs_decode_is_the_files_own(either: Pair) -> None:
    ours, theirs = view(either, either.canary), view(either, either.tuned)
    assert (theirs.model, theirs.rom_map) == (either.kit.model, either.rom_map)
    assert theirs.model is either.kit.model and theirs.canary is None and theirs.slot(1) == 1
    assert ours.canary is not None and ours.slot(1) is None
    check_image(either.canary, ours.model)
    assert ours.model.program.calibration_id == RECIPE.calibration.calibration_id.value
    # UpRev's state is nowhere in the decode of a program that does not have it.
    said = {o.spec for node in ours.model.nodes for o in node.observed_as}
    assert not said & set(UPREV_STATE)
    assert set(UPREV_STATE) <= {o.spec for node in theirs.model.nodes for o in node.observed_as}


def test_unknown_code_with_our_id_is_still_refused(pair: Pair) -> None:
    other = with_byte(pair.canary, 0x040000)
    seen = view(pair, other)
    assert seen.canary is None and map_in(other, pair.rom_map, [RECIPE]) is pair.rom_map
    with pytest.raises(ApplicationModelRefusalError):
        check_image(other, seen.model)
    with pytest.raises(TwinRefusalError) as refused:
        table(pair, other)
    assert refused.value.reason == "wrong_program"


def test_our_rom_read_with_uprevs_decode_is_refused(pair: Pair) -> None:
    """The control: without the view nothing accepts it."""
    with pytest.raises(ApplicationModelRefusalError):
        check_image(pair.canary, pair.kit.model)


# --- fuel target -----------------------------------------------------------------------


def _every_lookup(chosen: ResolvedTable, pair: Pair) -> list[tuple[int | None, int]]:
    """The predicted word and cell over the whole load axis, at rpms on and between the
    breakpoints, with the pedal flag clear and set."""
    definition, _ = load_twin_definition(pair.profile)
    out = []
    for rpm in range(0, 640, 16):
        for load in range(0, 256, 3):
            for flag in (0, 1):
                p = predict(chosen, definition, rpm_raw=rpm, load_raw=load, flag_raw=flag)
                out.append((p.word, p.lookup.value) if p.lookup is not None else (p.word, -1))
    return out


def test_the_fuel_target_is_the_same_at_every_operating_point(either: Pair) -> None:
    theirs, ours = table(either, either.tuned), table(either, either.canary)
    assert (theirs.slot, ours.slot) == (1, None)
    assert ours.cells == theirs.cells
    assert ours.load_point_scaler == theirs.load_point_scaler
    want = _every_lookup(theirs, either)
    assert _every_lookup(ours, either) == want and len({w for w, _ in want}) > 5


def test_one_changed_cell_shows(pair: Pair) -> None:
    want = _every_lookup(table(pair, pair.tuned), pair)
    changed = table(pair, with_byte(pair.canary, FUEL_TARGETS + 27))
    got = _every_lookup(changed, pair)
    assert 0 < sum(a != b for a, b in zip(got, want, strict=True)) < len(want)


def _scored(pair: Pair, image: bytes, frame: pd.DataFrame, **kwargs: Any) -> list[dict[str, Any]]:
    definition, sha = load_twin_definition(pair.profile)
    out = evaluate_session(frame, definition, table(pair, image), definition_sha256=sha, **kwargs)
    # Less what names the image and the evidence for its slot.
    return [
        {
            **{k: v for k, v in r.items() if k not in ("provenance", "map_identity")},
            "reasons": [x for x in r["reasons"] if x not in SLOT_REASONS],
        }
        for r in out["records"]
    ]


#: The reasons that come from UpRev's map-switch state alone.
SLOT_REASONS = {
    "map_uninitialised",
    "slot_ambiguous",
    "slot_unresolved",
    "map_switching",
    "map_identity_unbracketed",
    "awaiting_identity_read",
}


def _without_uprev(frame: pd.DataFrame) -> pd.DataFrame:
    return frame[~frame["channel"].isin(UPREV_STATE)].reset_index(drop=True)


@pytest.mark.parametrize(
    ("kwargs", "edit", "evaluate"),
    [
        ({}, None, {}),
        *(
            (kwargs, edit, evaluate)
            for kwargs, edit, evaluate, _state, reason in NAMED_STATES
            if reason not in SLOT_REASONS and "table" not in evaluate
        ),
    ],
)
def test_a_session_is_scored_the_same_without_uprevs_state(
    pair: Pair, kwargs: dict[str, Any], edit: Callable[..., Any] | None, evaluate: dict[str, Any]
) -> None:
    frame = phi_session(**kwargs)
    frame = frame if edit is None else edit(frame)
    theirs = _scored(pair, pair.tuned, frame, **evaluate)
    ours = _scored(pair, pair.canary, _without_uprev(frame), **evaluate)
    assert len(ours) == len(theirs) == 1
    if theirs[0]["state"] == "pending":
        # Still waiting for the next slot read, UpRev's sample has no table to predict from.
        assert ours[0]["state"] == "pending" and ours[0]["reason"] not in SLOT_REASONS
        return
    assert ours == theirs


@pytest.mark.parametrize("reads", [{"magic": 0}, {"selector": 2}, {"active": 2}])
def test_whatever_our_rom_keeps_at_uprevs_addresses_is_not_a_map_state(
    pair: Pair, reads: dict[str, Any]
) -> None:
    """A capture armed before the id was read holds some of these reads."""
    good = _scored(pair, pair.canary, _without_uprev(phi_session()))
    assert _scored(pair, pair.canary, phi_session(**reads)) == good
    assert _scored(pair, pair.tuned, phi_session(**reads))[0]["reason"] in SLOT_REASONS


# --- the other tables an analysis reads ------------------------------------------------


def _plain(value: Any) -> dict[str, Any]:
    """A calibration less what names the image, the program and the slot."""
    names = ("image_sha256", "revision", "program_id", "slot", "name", "source_path")
    return {
        f.name: getattr(value, f.name)
        for f in dataclasses.fields(value)
        if f.name not in (*names, "table_ids", "image_format")
    }


def _cells(value: Any) -> Any:
    """A context lookup by its numbers: the table's own id says where it sits."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: _cells(getattr(value, f.name))
            for f in dataclasses.fields(value)
            if f.name not in ("table_id", "slot")
        }
    return value


def test_the_air_charge_and_pulse_calibrations_are_the_same(either: Pair) -> None:
    kit = either.kit
    theirs, ours = (
        resolve_image(kit, image, image_sha256=sha256_hex(image), slot=1, rom_levers=True)
        for image in (either.tuned, either.canary)
    )
    assert dict(ours.refusals) == dict(theirs.refusals) and ours.slot is None
    assert isinstance(ours.air, AirChargeCalibration) and theirs.air is not None
    assert _plain(ours.air) == _plain(theirs.air)
    assert ours.pulse == theirs.pulse


def test_the_operating_context_is_the_same(either: Pair) -> None:
    definition, _ = load_context_definition(either.profile)

    def context(image: bytes) -> dict[str, Any]:
        seen = view(either, image)
        found = resolve_context(
            image,
            seen.rom_map,
            definition,
            application_model=(seen.model, either.kit.model_sha256),
            expected_sha256=sha256_hex(image),
            slot=seen.slot(1),
        )
        return {k: _cells(v) for k, v in _plain(found).items()}

    assert context(either.canary) == context(either.tuned)


def test_the_fuel_comp_bytes_are_the_same(pair: Pair, tmp_path: Path) -> None:
    declaration = load_fuel_comp_declaration(pair.profile)
    images = {"uprev": pair.tuned, "canary": pair.canary}
    for name, image in images.items():
        (tmp_path / f"{name}.bin").write_bytes(image)
    resolver = RevisionImageResolver(
        TuneRevisionRegistry(
            revisions=[
                TuneRevision(
                    revision=name, flashed_at=T0, rom_file=f"{name}.bin", image_sha256=sha256_hex(i)
                )
                for name, i in images.items()
            ]
        ),
        pair.rom_map,
        declaration.rom,
        programs=programs_under(pair.profile.parent),
        rom_dirs=[tmp_path],
        slot=declaration.program.map_slot,
    )
    theirs, ours = resolver.resolve("uprev"), resolver.resolve("canary")
    assert (theirs.slot, ours.slot) == (1, None)
    assert _plain(ours) == _plain(theirs)


# --- tables changed in RAM -------------------------------------------------------------


@pytest.fixture(scope="module")
def windows(pair: Pair) -> tuple[bytes, bytes]:
    """The live window as flashed, and with one fuel target raised."""
    seen = view(pair, pair.canary)
    flashed = flashed_window(pair.canary, seen)
    offset = next(t.offset for t in RECIPE.receiver.tables if t.id == "fuel_targets")
    return flashed, with_byte(flashed, offset + 27)


def ran(window: bytes | None, flashed: bytes) -> RanTables:
    known = window is not None
    ran_id = None if window is None else table_id(window)
    return RanTables(None, None, ran_id, table_id(flashed), window, known=known)


def test_the_window_is_the_one_the_receiver_fills(pair: Pair) -> None:
    seen = view(pair, pair.canary)
    assert flashed_window(pair.canary, seen) == flashed_table(
        pair.canary,
        receiver_layout(
            RECIPE.receiver,
            load_ram_tables(PLATFORM / "ram_tables.yaml", pair.rom_map),
            seen.rom_map,
        ),
    )


def test_a_changed_window_is_read_as_the_image_that_ran(
    pair: Pair, windows: tuple[bytes, bytes]
) -> None:
    flashed, changed = windows
    seen = view(pair, pair.canary)
    assert image_that_ran(pair.canary, seen, ran(flashed, flashed)) is pair.canary
    running = image_that_ran(pair.canary, seen, ran(changed, flashed))
    assert [i for i, (a, b) in enumerate(zip(running, pair.canary, strict=True)) if a != b] == [
        FUEL_TARGETS + 27
    ]
    assert flashed_window(running, seen) == changed
    assert with_ram_tables(running, seen, flashed) == pair.canary
    # And its table is the changed one: what the ECM ran, not what was flashed.
    assert table(pair, running).cells != table(pair, pair.canary).cells


def test_what_ran_is_never_assumed(pair: Pair, windows: tuple[bytes, bytes]) -> None:
    flashed, changed = windows
    ours, theirs = view(pair, pair.canary), view(pair, pair.tuned)

    def reason(image: bytes, seen: ProgramView, found: RanTables | None) -> str:
        with pytest.raises(RanTablesError) as refused:
            image_that_ran(image, seen, found)
        return refused.value.reason

    assert reason(pair.canary, ours, None) == RAM_TABLES_UNRECORDED
    assert reason(pair.canary, ours, ran(None, flashed)) == RAM_TABLES_UNKNOWN
    assert reason(pair.canary, ours, ran(changed, changed)) == FLASHED_TABLES_DIFFER
    assert reason(pair.tuned, theirs, ran(changed, flashed)) == RAM_TABLES_CHANGED
    assert reason(pair.tuned, theirs, ran(None, flashed)) == RAM_TABLES_UNKNOWN
    # Every drive before RAM changes has no record, and nothing is asked of it.
    assert image_that_ran(pair.tuned, theirs, None) is pair.tuned


def _session(path: Path, *rows: tuple[str, bytes | None], flashed: bytes) -> Path:
    path.mkdir()
    lines = [
        {
            "at": f"2027-01-05T17:{minute:02d}:00+00:00",
            "event": event,
            "table_id": None if window is None else table_id(window),
            "flashed_table_id": table_id(flashed),
            "table_hex": None if window is None else window.hex(),
        }
        for minute, (event, window) in enumerate(rows)
    ]
    (path / RAM_TABLE_RECORD).write_text("".join(json.dumps(line) + "\n" for line in lines))
    return path


def _drive(session: Path, *, engine_until: int) -> None:
    """Two minutes of rpm from the record's first row on, a read a second."""
    pd.DataFrame(
        {
            "timestamp": pd.date_range("2027-01-05T17:00:00Z", periods=120, freq="s", unit="us"),
            "source": "obd",
            "channel": "RPM",
            "value_number": [2000.0 if s <= engine_until else 0.0 for s in range(120)],
        }
    ).to_parquet(session / "telemetry-00000.parquet")


def test_the_runner_and_the_session_image_agree_on_what_a_session_ran(
    pair: Pair, windows: tuple[bytes, bytes], tmp_path: Path
) -> None:
    flashed, changed = windows
    seen = view(pair, pair.canary)

    def ecu(image: bytes) -> Any:
        return resolve_image(pair.kit, image, image_sha256=sha256_hex(image), slot=1)

    def refusal(session: Path, image: bytes) -> str:
        with pytest.raises(TwinRunnerRefusalError) as refused:
            _check_ran(session, ecu(image))
        return refused.value.reason

    as_flashed = _session(tmp_path / "a", ("running", flashed), flashed=flashed)
    _check_ran(as_flashed, ecu(pair.canary))
    assert session_image(pair.canary, seen, as_flashed) is pair.canary

    other = _session(tmp_path / "b", ("running", changed), flashed=flashed)
    assert refusal(other, pair.canary) == RAM_TABLES_CHANGED
    _check_ran(other, ecu(session_image(pair.canary, seen, other)))

    both = _session(tmp_path / "c", ("running", flashed), ("applied", changed), flashed=flashed)
    assert refusal(both, pair.canary) == RAM_TABLES_CHANGED
    with pytest.raises(RanTablesError) as refused:
        session_image(pair.canary, seen, both)
    assert refused.value.reason == RAM_TABLES_CHANGED

    broke_off = _session(tmp_path / "d", ("running", flashed), ("unknown", None), flashed=flashed)
    for image, its in ((pair.canary, seen), (pair.tuned, view(pair, pair.tuned))):
        assert refusal(broke_off, image) == RAM_TABLES_UNKNOWN
        with pytest.raises(RanTablesError) as refused:
            session_image(image, its, broke_off)
        assert refused.value.reason == RAM_TABLES_UNKNOWN
    # A stop: our ROM is read again after it, and nothing says what it ran until then. No
    # other is read unasked, and a restart loads what was flashed.
    stopped = _session(tmp_path / "f", ("running", flashed), ("stopped", None), flashed=flashed)
    assert refusal(stopped, pair.canary) == RAM_TABLES_UNKNOWN
    _check_ran(stopped, ecu(pair.tuned))
    assert session_image(pair.tuned, view(pair, pair.tuned), stopped) is pair.tuned
    # A stretch with the engine off is left out by both: the key was turned off, and the
    # rest of the vehicle was recorded for a while. With the engine running it would count.
    for name, ends, whole in (("g", 45, True), ("h", 75, False)):
        parked = _session(tmp_path / name, ("running", changed), ("stopped", None), flashed=flashed)
        _drive(parked, engine_until=ends)
        if whole:
            its_own = session_image(pair.canary, seen, parked)
            assert flashed_window(its_own, seen) == changed
            _check_ran(parked, ecu(its_own))
            continue
        assert refusal(parked, pair.canary) == RAM_TABLES_UNKNOWN
        with pytest.raises(RanTablesError) as counted:
            session_image(pair.canary, seen, parked)
        assert counted.value.reason == RAM_TABLES_UNKNOWN
    # And the runner asks before it computes anything.
    with pytest.raises(TwinRunnerRefusalError) as unasked:
        run_twin(broke_off, pair.kit, ecu(pair.canary), plant_version=pair.kit.plant.plant_version)
    assert unasked.value.reason == RAM_TABLES_UNKNOWN
    bare = tmp_path / "e"
    bare.mkdir()
    assert refusal(bare, pair.canary) == RAM_TABLES_UNRECORDED
    _check_ran(bare, ecu(pair.tuned))


def test_the_calibration_id_is_read_through_the_images_own_map(pair: Pair) -> None:
    own = map_in(pair.canary, pair.rom_map, [*programs_under(pair.profile.parent)])
    assert read_calibration_id(pair.canary, own) == RECIPE.calibration.calibration_id.value
    assert own.map_slots is None and load_application_model(pair.profile)[1]
