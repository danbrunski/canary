"""A memory channel of one program is not polled from another (W12.E4).

UpRev's patch keeps its map-switch state at 0xFFFFB003-B008. CANary's own ROM has no such
state and keeps its staged tables there, so the same read answers with something else.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from src.collection import capture_generation, tuning_profile
from src.collection.can_obd_loop import _loop_request_verdict
from src.collection.capture_profiles import CaptureProfile, CaptureProfileCatalog
from src.collection.capture_quality import evaluate_capture_quality
from src.collection.obd_scheduler import CanObdSpec, PollRequest, build_poll_requests
from src.config import CanBusConfig
from src.decode.dids import (
    DidMap,
    channels_of_other_programs,
    load_did_map,
    memory_channels,
    select_memory_channels,
)
from src.paths import DATA_DIR, DIDS_YAML
from src.storage.capture_manifest import read_capture_manifest, restate_capture_profile
from src.storage.parquet_writer import ParquetTelemetryWriter
from src.yaml_load import load_yaml
from tests.capture_builders import activate_default_profile

UPREV, OURS, OURS_V3 = "1ZS44A00000", "1ZS44ACAN01", "1ZS44ACAN03"
MAP_STATE = {"ECM_UPREV_MAP_SELECTOR", "ECM_UPREV_MAGIC", "ECM_ACTIVE_MAP"}
#: The pressure correction's own state (receiver version 3, W12.F8).
FLOW_STATE = {c.name for c in memory_channels() if c.window == "flow_correction"}
CATALOG = CaptureProfileCatalog.model_validate(
    load_yaml((DATA_DIR / "nissan-xterra-2008" / "capture_profiles.yaml").read_text())
)


def _profile(name: str) -> CaptureProfile:
    found = CATALOG.by_name(name)
    assert found is not None
    return found


TWIN = _profile("twin")


@pytest.fixture(autouse=True)
def _process_state() -> Iterator[None]:
    tuning_profile.reset_ecu_calibration()
    activate_default_profile()
    yield
    tuning_profile.reset_ecu_calibration()
    activate_default_profile()


def _memory_requests(profile: CaptureProfile) -> list[PollRequest]:
    spec = CanObdSpec(
        can=CanBusConfig(interface="virtual", channel="programs", bitrate=500000),
        poll_rate_hz=1.0,
        memory=select_memory_channels(profile.memory),
    )
    return [r for r in build_poll_requests(None, spec) if r.memory_read is not None]


def _sent(profile: CaptureProfile, *, forced: bool = False) -> set[str]:
    """The channels whose reads the loop would send."""
    requests = _memory_requests(profile)
    names: set[str] = set()
    for i, request in enumerate(requests):
        verdict = _loop_request_verdict(None, True, {i} if forced else set(), i, request)
        assert request.memory_read is not None
        if verdict.eligible:
            names |= {c.name for c in request.memory_read.channels}
    return names


def test_only_the_map_switch_and_the_correction_belong_to_one_program() -> None:
    assert FLOW_STATE
    assert channels_of_other_programs(OURS) == MAP_STATE | FLOW_STATE
    assert channels_of_other_programs(OURS_V3) == MAP_STATE
    assert channels_of_other_programs(UPREV) == FLOW_STATE
    assert channels_of_other_programs(None) == frozenset()


@pytest.mark.parametrize("name", [p.name for p in CATALOG.profiles])
@pytest.mark.parametrize("reported", [None, UPREV])
def test_a_profile_loses_only_the_correction_on_uprevs_program_and_nothing_before_the_id(
    name: str, reported: str | None
) -> None:
    profile = _profile(name)
    tuning_profile.record_ecu_calibration_id(reported)
    generation = capture_generation.current()
    tuning_profile.activate(profile, source="test")
    left_out = FLOW_STATE & set(profile.memory) if reported == UPREV else set()
    kept = [name for name in profile.memory if name not in left_out]
    if not left_out:
        assert tuning_profile.active_profile() == profile
    assert tuning_profile.snapshot()["memory"] == kept
    assert set(tuning_profile.memory_left_out()) == left_out
    if profile.memory:
        assert _sent(profile) == set(kept)
    # The id read again changes nothing, so the capture's rounds are not restarted.
    tuning_profile.record_ecu_calibration_id(reported)
    assert capture_generation.current() == generation + 1  # the activation's own


def test_canarys_program_is_not_asked_for_uprevs_state() -> None:
    assert MAP_STATE & set(TWIN.memory)  # else this proves nothing
    tuning_profile.record_ecu_calibration_id(OURS)
    tuning_profile.activate(TWIN, source="test")
    assert _sent(TWIN) == set(TWIN.memory) - MAP_STATE
    # A one-shot trigger_poll lifts the profile's selection, never this.
    assert _sent(TWIN, forced=True) == set(TWIN.memory) - MAP_STATE
    snapshot = tuning_profile.snapshot()
    assert not MAP_STATE & set(snapshot["memory"])
    assert set(snapshot["memory_left_out"]) == MAP_STATE & set(TWIN.memory)
    # Everything else in the profile is as it was.
    kept = tuning_profile.active_profile()
    assert (kept.mode01, kept.mode22, kept.name) == (TWIN.mode01, TWIN.mode22, TWIN.name)


def test_the_id_read_during_a_capture_replans_it_once_and_a_flash_puts_it_back() -> None:
    tuning_profile.activate(TWIN, source="test")
    assert _sent(TWIN) == set(TWIN.memory)
    before = capture_generation.current()
    tuning_profile.record_ecu_calibration_id(OURS)
    assert capture_generation.current() == before + 1
    assert _sent(TWIN) == set(TWIN.memory) - MAP_STATE
    tuning_profile.record_ecu_calibration_id(OURS)
    assert capture_generation.current() == before + 1
    # Flashed back to the UpRev program: what the ECM reported is forgotten.
    tuning_profile.forget_ecu_calibration_id()
    assert _sent(TWIN) == set(TWIN.memory)
    tuning_profile.record_ecu_calibration_id(UPREV)
    assert tuning_profile.active_profile() == TWIN
    assert capture_generation.current() == before + 2


def test_a_restored_profile_is_the_one_that_was_activated() -> None:
    tuning_profile.record_ecu_calibration_id(OURS)
    tuning_profile.activate(TWIN, source="test")
    assert tuning_profile.selected_profile() == TWIN
    assert tuning_profile.activate(_profile("tuning"), source="test") == TWIN


def test_a_weight_and_a_kline_read_go_with_the_channel() -> None:
    profile = TWIN.model_copy(
        update={
            "kline": ("ECM_UPREV_MAGIC", *TWIN.kline),
            "memory_rate_weights": {"ECM_ACTIVE_MAP": 0.1},
        }
    )
    tuning_profile.record_ecu_calibration_id(OURS)
    polled = tuning_profile.on_this_program(profile)
    assert polled.kline == TWIN.kline
    assert polled.memory_rate_weights == {}
    assert CaptureProfile.model_validate(polled.model_dump()) == polled


def _missing(profile: dict[str, object]) -> set[str]:
    """The channels the judge calls unanswered in a capture that answered all but
    UpRev's state."""
    answered = {
        f"mem:{name}": {
            "observations": 60,
            "median_interarrival_s": 1.0,
            "first_s": 0.0,
            "last_s": 60.0,
        }
        for name in TWIN.memory
        if name not in MAP_STATE
    }
    quality = evaluate_capture_quality(
        profile={**profile, "mode01": {}, "mode22": []},
        scheduler={},
        lifetime={"elapsed_s": 60.0, "channels": answered},
        requests=[
            {
                "channel": f"mem:{name}",
                "profile_channel": name,
                "kind": "memory",
                "decoded_channels": [f"mem:{name}"],
                "capture_selected": True,
            }
            for name in profile["memory"]  # type: ignore[attr-defined]
        ],
    )
    return {
        str(channel).upper().removeprefix("MEM:")
        for failure in quality.failures
        if failure["clause"] == "unanswered_input"
        for channel in failure["channels"]
    }


def test_the_judge_does_not_miss_a_channel_left_out() -> None:
    tuning_profile.activate(TWIN, source="test")
    whole = tuning_profile.snapshot()
    # The control: asked for and never answered is a failure.
    assert MAP_STATE & _missing(whole) == MAP_STATE & set(TWIN.memory)
    tuning_profile.record_ecu_calibration_id(OURS)
    assert not MAP_STATE & _missing(tuning_profile.snapshot())


def test_a_capture_armed_before_the_id_was_read_is_corrected(tmp_path: Path) -> None:
    writer = ParquetTelemetryWriter(tmp_path)
    writer.enter_capture_mode(TWIN, "x", None, {"members": []})
    session = writer.paths.root
    left_out = sorted(MAP_STATE & set(TWIN.memory))
    tuning_profile.record_ecu_calibration_id(OURS)
    polled = tuning_profile.on_this_program(TWIN).model_dump(mode="json")
    assert restate_capture_profile(session, left_out, polled, {"members": [{"channel": "x"}]})
    manifest = read_capture_manifest(session)
    assert manifest is not None and manifest.profile == "twin"
    assert not MAP_STATE & set(manifest.profile_snapshot["memory"])
    assert manifest.profile_snapshot["memory_left_out"] == left_out
    assert manifest.resolved_polling_plan == {"members": [{"channel": "x"}]}
    assert not restate_capture_profile(session, left_out, polled, {})  # nothing left to correct


def test_a_window_is_one_programs() -> None:
    raw = load_did_map(DIDS_YAML).model_dump()
    channel = next(c for c in raw["memory"] if c["name"] == "ECM_ACTIVE_MAP")
    channel["calibration_ids"] = None
    with pytest.raises(ValueError, match="mixes channels of different programs"):
        DidMap.model_validate(raw)
