"""A session is judged by the engine it was recorded on, never by today's.

The Xterra was naturally aspirated until its last recording of 2026-11-12 and
supercharged from 2026-12-25. Its dates live only in the simulator contract;
these check the join with ``fuel_system.yaml`` and every way it can refuse.
"""

from __future__ import annotations

import argparse
import pickle
import shutil
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml

from scripts import tuning_report
from src.analysis import tuning_digest
from src.analysis.engine_builds import (
    EngineBuildRefusalError,
    EngineBuilds,
    delivery_labels,
    load_engine_builds,
)
from src.analysis.fuel_system import FUEL_SYSTEM_FILE
from src.analysis.sim_contract import CONTRACT_FILE
from src.mcp_server.tools import tuning_analysis
from src.storage.parquet_writer import write_records_to_parquet
from src.telemetry import TelemetryRecord
from src.yaml_load import load_yaml

PROFILE = Path("data/nissan-xterra-2008")
AEROMOTIVE = "na_stock_injectors_aeromotive_pump_2026_10"


def _profile(tmp: Path) -> Path:
    for name in (FUEL_SYSTEM_FILE, CONTRACT_FILE):
        shutil.copy(PROFILE / name, tmp / name)
    return tmp


def _edit(path: Path, change: Any) -> None:
    raw = load_yaml(path.read_text())
    change(raw)
    path.write_text(yaml.safe_dump(raw))


@pytest.mark.parametrize(
    ("session", "configuration", "induction"),
    [
        ("_capture-tuning-2026-08-01T120000", "na_stock_injectors_2026_10", "naturally_aspirated"),
        ("2026-10-26T003159", AEROMOTIVE, "naturally_aspirated"),
        ("2026-11-12T064649", AEROMOTIVE, "naturally_aspirated"),  # the last directory
        ("2026-12-25T230639", "supercharged_2026_12", "forced"),  # the first after it
        ("_capture-fuel-map-2026-12-27T014513", "supercharged_2026_12", "forced"),
    ],
)
def test_the_xterra_sessions_fall_on_their_own_engine(
    session: str, configuration: str, induction: str
) -> None:
    # The profile's undated value is whatever it is today; it must not matter.
    for undated in ("forced", "naturally_aspirated", "undeclared"):
        build = load_engine_builds(PROFILE, induction=undated).for_session(Path(session))
        assert (build.hardware_configuration, build.induction) == (configuration, induction)
        assert build.fuel_system is not None


@pytest.mark.parametrize(
    ("session", "reason"),
    [
        ("2026-10-25T120000", "engine_build_changeover"),  # the pump change
        ("2026-12-01T120000", "engine_build_changeover"),  # the supercharger going on
        ("bench-notes", "session_date_unresolved"),
    ],
)
def test_a_delivery_error_on_an_unplaced_session_is_labelled_unresolved(
    session: str, reason: str
) -> None:
    labels = delivery_labels(load_engine_builds(PROFILE, induction="forced"), Path(session))
    assert labels["induction"] == "unresolved", reason
    assert "hardware_configuration" not in labels
    assert "which engine recorded the session is not known" in labels["limitations"]


def test_a_delivery_error_says_which_engine_and_what_it_leaves_out() -> None:
    builds = load_engine_builds(PROFILE, induction="undeclared")
    boosted = delivery_labels(builds, Path("_capture-tuning-2026-12-27T014513"))
    assert boosted["induction"] == "forced"
    assert boosted["hardware_configuration"] == "supercharged_2026_12"
    assert "not a MAF or injector-constant error" in boosted["limitations"]
    before = delivery_labels(builds, Path("_capture-tuning-2026-11-11T174602"))
    assert before["induction"] == "naturally_aspirated"
    assert "boost" not in before["limitations"]
    undated = delivery_labels(
        EngineBuilds.undated(induction="undeclared", fuel_system=None), Path("anything")
    )
    assert undated["induction"] == "undeclared"


def test_the_drive_digest_says_when_a_delivery_error_is_from_a_boosted_drive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = SimpleNamespace(n=33, delay_sensitivity=None, as_dict=lambda: {"n": 33})
    monkeypatch.setattr(tuning_digest, "_mode01_delivery", lambda *_: result)
    context = SimpleNamespace(
        mode01_wot=object(),
        calibration=object(),
        engine_builds=load_engine_builds(PROFILE, induction="undeclared"),
    )

    def notes(session: str) -> list[str]:
        inputs = SimpleNamespace(
            session_dir=Path(session),
            context=context,
            did_continuous=False,
            semantic=None,
            section=lambda _name: {},
        )
        delivery, notes = tuning_digest._delivery(cast(Any, inputs))
        assert delivery == {"n": 33}
        return notes

    assert ["boosted engine" in note for note in notes("2026-12-27T014513")] == [True]
    assert notes("2026-11-11T174602") == []
    assert ["is not known" in note for note in notes("2026-12-01T120000")] == [True]


def test_the_mcp_tool_and_the_report_name_the_engine_behind_a_delivery_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    context = SimpleNamespace(
        engine_builds=load_engine_builds(PROFILE, induction="undeclared"),
        calibration=object(),
        rpm_bands=(),
        lambda_delivery=None,
        registry=None,
        mode01_exclusion_note=None,
        resolve_min_load=lambda _floor: 75.0,
    )
    result = SimpleNamespace(
        n=0,
        measured_spec="obd:O2_WR_LAMBDA_S1",
        pairing={
            "max_separation_s": 0.25,
            "target_source": "target",
            "measured_source": "measured",
            "transport_delay_modelled": True,
        },
        delay_sensitivity=None,
        gates={"filtered": {}},
        as_dict=lambda: {"n": 0},
    )
    boosted = "_capture-tuning-2026-12-27T014513"
    for module in (tuning_analysis, tuning_report):
        monkeypatch.setattr(module, "TuningContext", SimpleNamespace(from_config=lambda _: context))
        monkeypatch.setattr(module, "delivery_error", lambda *_a, **_k: result)
    config = SimpleNamespace(collection=SimpleNamespace(storage_path=Path()))
    monkeypatch.setattr(tuning_analysis, "_scoped", lambda *_: config)
    monkeypatch.setattr(tuning_analysis, "resolve_session", lambda _root, name: Path(name))
    monkeypatch.setattr(tuning_analysis, "_capability_payload", lambda *_: {})
    answer = tuning_analysis.get_delivery_error(Path("unread.yaml"), session=boosted)
    assert answer["engine"] == delivery_labels(context.engine_builds, Path(boosted))
    assert answer["engine"]["induction"] == "forced"

    monkeypatch.setattr(tuning_report, "load_scoped_config", lambda *_: config)
    args = argparse.Namespace(session=boosted, measured="obd:O2_WR_LAMBDA_S1", min_load=None)
    tuning_report._run_delivery_error(args)
    assert "engine forced: boosted engine, no fuel-pressure term" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("session", "reason"),
    [
        ("2026-10-25T120000", "engine_build_changeover"),  # the pump change
        ("2026-12-01T120000", "engine_build_changeover"),  # the supercharger going on
        ("bench-notes", "session_date_unresolved"),
    ],
)
def test_a_session_that_cannot_be_placed_is_refused_by_name(session: str, reason: str) -> None:
    builds = load_engine_builds(PROFILE, induction="forced")
    with pytest.raises(EngineBuildRefusalError) as refused:
        builds.for_session(Path(session))
    assert refused.value.reason == reason


def test_the_stored_samples_date_a_session_before_its_name_does(tmp_path: Path) -> None:
    """A clock that was wrong when the directory was named: the data decides, as
    it does for the flash a session belongs to."""
    session = tmp_path / "2026-11-01T120000"
    stamp = datetime(2026, 12, 26, 12, tzinfo=UTC)
    write_records_to_parquet([TelemetryRecord.obd(stamp.timestamp(), "RPM", 800.0, "rpm")], session)
    builds = load_engine_builds(PROFILE, induction="undeclared")
    assert builds.for_session(session).hardware_configuration == "supercharged_2026_12"


def test_a_vehicle_with_no_dated_declaration_uses_its_profile_value(tmp_path: Path) -> None:
    builds = load_engine_builds(tmp_path, induction="undeclared")
    assert not builds.dated
    for session in ("2020-01-01T000000", "bench-notes"):
        build = builds.for_session(Path(session))
        assert build.induction == "undeclared" and build.fuel_system is None
        assert build.hardware_configuration is None
    raw = load_yaml((PROFILE / FUEL_SYSTEM_FILE).read_text())["builds"][0]
    facts = {k: v for k, v in raw.items() if k not in ("hardware_configurations", "induction")}
    (tmp_path / FUEL_SYSTEM_FILE).write_text(yaml.safe_dump({"schema_version": 1, **facts}))
    build = load_engine_builds(tmp_path, induction="forced").for_session(Path("bench-notes"))
    assert build.induction == "forced" and build.fuel_system is not None


def test_a_build_nobody_described_is_refused_and_a_stray_name_does_not_load(
    tmp_path: Path,
) -> None:
    data = _profile(tmp_path)
    _edit(data / FUEL_SYSTEM_FILE, lambda raw: raw["builds"].pop())
    builds = load_engine_builds(data, induction="forced")
    with pytest.raises(EngineBuildRefusalError) as refused:
        builds.for_session(Path("2026-12-26T120000"))
    assert refused.value.reason == "engine_build_not_declared"
    _edit(
        data / FUEL_SYSTEM_FILE,
        lambda raw: raw["builds"][0]["hardware_configurations"].append("no_such_build"),
    )
    with pytest.raises(ValueError, match="no_such_build"):
        load_engine_builds(data, induction="forced")
    (data / CONTRACT_FILE).unlink()
    with pytest.raises(ValueError, match="to date them"):
        load_engine_builds(data, induction="forced")


def test_the_builds_cross_into_the_analysis_child() -> None:
    builds = pickle.loads(pickle.dumps(load_engine_builds(PROFILE, induction="forced")))
    assert builds.for_session(Path("2026-12-26T120000")).induction == "forced"
