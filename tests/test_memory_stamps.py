"""The catalog a RAM-channel check uses: the repo's, with this vehicle's stamps (W12.E5)."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.config import CanaryConfig
from src.control.calibration import (
    memory_catalog,
    memory_channels_payload,
    memory_stamps_path,
    record_memory_stamps,
)
from src.decode.dids import MemoryChannel, load_did_map
from src.paths import DIDS_YAML


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "repo" / "dids.yaml"
    path.parent.mkdir()
    path.write_text(DIDS_YAML.read_text())
    return path


def _window(config: CanaryConfig, source: Path) -> list[MemoryChannel]:
    members = memory_catalog(config, source).memory
    return [c for c in members if c.window == "spark"]


def test_with_no_stamps_it_is_the_repos_catalog(daemon_config: CanaryConfig, source: Path) -> None:
    assert memory_catalog(daemon_config, source) == load_did_map(source)
    assert not memory_stamps_path(daemon_config).exists()


def test_stamps_are_kept_and_shown(daemon_config: CanaryConfig, source: Path) -> None:
    names = [c.name for c in _window(daemon_config, source)]
    assert len(names) > 1
    stamps: dict[str, str | None] = dict.fromkeys(names)
    stamps[names[1]] = "no check of its own"
    assert record_memory_stamps(daemon_config, source, stamps, "NEW-1") == len(names)
    assert record_memory_stamps(daemon_config, source, stamps, "NEW-1") == 0
    shown = {c["name"]: c for c in memory_channels_payload(daemon_config, source)["channels"]}
    assert {shown[name]["verified_tune_revision"] for name in names} == {"NEW-1"}
    assert shown[names[1]]["revision_carried_reason"] == "no check of its own"
    untouched = {c.name: c for c in load_did_map(source).memory if c.name not in names}
    assert all(
        shown[name]["verified_tune_revision"] == c.verified_tune_revision
        for name, c in untouched.items()
    )


def test_a_repo_change_reaches_the_check_after_a_stamp(
    daemon_config: CanaryConfig, source: Path
) -> None:
    """The bench, 2027-01-01: the copy made by an earlier verify hid ``memory_session``."""
    full = source.read_text()
    source.write_text(full.replace("  memory_session: 0xFB\n", ""))
    (stale := memory_stamps_path(daemon_config).parent).mkdir(parents=True, exist_ok=True)
    (stale / "dids.yaml").write_text(source.read_text())
    names = [c.name for c in _window(daemon_config, source)]
    record_memory_stamps(daemon_config, source, dict.fromkeys(names), "NEW-1")

    source.write_text(full)
    catalog = memory_catalog(daemon_config, source)
    assert catalog.access is not None and catalog.access.memory_session == 0xFB
    assert len(catalog.memory) == len(load_did_map(source).memory)
    assert {c.verified_tune_revision for c in catalog.memory if c.name in names} == {"NEW-1"}


def test_a_moved_channel_takes_its_whole_window_back_to_the_repos_stamps(
    daemon_config: CanaryConfig, source: Path
) -> None:
    members = _window(daemon_config, source)
    record_memory_stamps(daemon_config, source, dict.fromkeys(c.name for c in members), "NEW-1")
    path = memory_stamps_path(daemon_config)
    moved = path.read_text().replace(
        f'"address": {members[0].address}', f'"address": {members[0].address - 2}', 1
    )
    path.write_text(moved)
    assert {c.verified_tune_revision for c in _window(daemon_config, source)} == {
        members[0].verified_tune_revision
    }


def test_part_of_a_window_is_never_stamped_alone(daemon_config: CanaryConfig, source: Path) -> None:
    first = _window(daemon_config, source)[0]
    assert record_memory_stamps(daemon_config, source, {first.name: None}, "NEW-1") == 0
