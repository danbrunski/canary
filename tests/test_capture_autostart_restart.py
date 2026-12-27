"""An armed capture autostart outlives the daemon until it is disarmed (2026-12-26).

The power board switches the Pi off 30 minutes after every stop, so a rule kept
in memory was lost before each next drive.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.control import profile_capture
from src.control.capture_autostart import (
    CaptureAutostartRule,
    autostart_state_path,
    read_rule,
    write_rule,
)
from src.control.profile_capture import CaptureAutostart
from tests.configs import daemon_test_config
from tests.waits import settle, wait_until

RULE = CaptureAutostartRule(profile="fuel-map", coolant_min_c=None)


class _Session:
    """A session that records its starts; the real one is test_profile_capture's."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.profile_store = SimpleNamespace(
            load=lambda: SimpleNamespace(
                by_name=lambda name: object() if name == "fuel-map" else None
            )
        )

    async def start(self, request: Any) -> dict[str, Any]:
        self.started.append(request.profile)
        return {}


def _autostart(path: Path | None, *, live_source: Any = object()) -> tuple[Any, _Session]:  # noqa: B008
    session: Any = _Session()
    built = CaptureAutostart(
        session, live_source, lambda: None, tick_seconds=lambda: 3600.0, state_path=path
    )
    return built, session


async def test_the_next_daemon_records_the_next_drive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "control" / "capture_autostart.json"
    first, _ = _autostart(path)
    assert first.arm(RULE, publish=None)["survives_restart"] is True
    await first.aclose()  # the daemon stops; nobody disarmed

    second, session = _autostart(path)
    assert second.restore() is True
    events: list[str] = []
    second.attach_publisher(lambda action, _result, _payload: events.append(action))
    assert second.snapshot()["armed"] is True and second.snapshot()["survives_restart"] is True
    monkeypatch.setattr(
        profile_capture,
        "derive_from_live_source",
        lambda *_a, **_k: SimpleNamespace(state="engine_running", coolant_temp=20.0),
    )
    for _ in range(RULE.start_after_ticks):
        await second.tick()
    assert session.started == ["fuel-map"] and events == ["capture_profile.start"]
    await second.aclose()


async def test_disarming_is_remembered_too(tmp_path: Path) -> None:
    path = tmp_path / "capture_autostart.json"
    first, _ = _autostart(path)
    first.arm(RULE, publish=None)
    first.disarm()
    await first.aclose()
    second, _ = _autostart(path)
    assert second.restore() is False and second.snapshot() == {"armed": False}


async def test_a_rule_naming_a_tune_revision_ends_with_this_daemon(tmp_path: Path) -> None:
    """Kept, it would label the drives after the next flash with the old tune. It
    also replaces the rule on disk, so the older one cannot come back instead."""
    path = tmp_path / "capture_autostart.json"
    autostart, _ = _autostart(path)
    autostart.arm(RULE, publish=None)
    named = CaptureAutostartRule(profile="fuel-map", tune_revision="ZS44A-k106")
    assert autostart.arm(named, publish=None)["survives_restart"] is False
    await autostart.aclose()
    assert not path.exists()
    with pytest.raises(ValueError, match="tune revision"):
        write_rule(path, named)


@pytest.mark.parametrize(
    ("text", "live_source", "why"),
    [
        ("{not json", object(), "Expecting"),
        (json.dumps({"version": 2, "rule": RULE.to_dict()}), object(), "version 1"),
        (json.dumps({"version": 1, "rule": {"profile": "fuel-map"}}), object(), "fields"),
        (
            json.dumps({"version": 1, "rule": {**RULE.to_dict(), "coolant_min_c": "80"}}),
            object(),
            "wrong type",
        ),
        (
            json.dumps({"version": 1, "rule": {**RULE.to_dict(), "profile": "gone"}}),
            object(),
            "unknown profile: gone",
        ),
        (json.dumps({"version": 1, "rule": RULE.to_dict()}), None, "no live telemetry source"),
    ],
)
async def test_a_kept_rule_that_cannot_be_armed_says_why_and_stays(
    tmp_path: Path, text: str, live_source: Any, why: str
) -> None:
    path = tmp_path / "capture_autostart.json"
    path.write_text(text)
    autostart, _ = _autostart(path, live_source=live_source)
    assert autostart.restore() is False
    snapshot = autostart.snapshot()
    assert snapshot["armed"] is False and why in snapshot["restore_error"]
    assert path.read_text() == text


async def test_an_unwritable_file_still_arms_and_says_it_will_not_last(tmp_path: Path) -> None:
    blocked = tmp_path / "a-file"
    blocked.write_text("")
    autostart, _ = _autostart(blocked / "capture_autostart.json")
    snapshot = autostart.arm(RULE, publish=None)
    await autostart.aclose()
    assert snapshot["armed"] is True and snapshot["survives_restart"] is False


async def test_run_daemon_restores_the_rule_beside_its_control_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wiring. Without live inference the rule cannot fire, so the daemon's own
    autostart must report that it read the file and why nothing is armed."""
    from src.daemon import build_components
    from src.daemon import runtime as runtime_mod
    from src.storage.parquet_writer import ParquetTelemetryWriter

    config = daemon_test_config(tmp_path)
    path = autostart_state_path(config)
    write_rule(path, RULE)
    built: list[CaptureAutostart] = []
    restore = CaptureAutostart.restore

    def recording(self: CaptureAutostart) -> bool:
        armed = restore(self)
        built.append(self)
        return armed

    monkeypatch.setattr(CaptureAutostart, "restore", recording)
    stop = asyncio.Event()
    task = asyncio.create_task(
        runtime_mod.run_daemon(
            config,
            stop,
            collectors=[],
            writer=ParquetTelemetryWriter(config.collection.storage_path),
            components=build_components(config),
            enable_live_inference=False,
        )
    )
    try:
        await wait_until(lambda: bool(built), what="the daemon reading the kept rule")
    finally:
        stop.set()
        await settle(task)
    assert built[0].state_path == path
    assert "no live telemetry source" in built[0].snapshot()["restore_error"]
    assert read_rule(path) == RULE
