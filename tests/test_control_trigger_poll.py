"""Tests for the /control/trigger_poll route (force-poll on demand)."""

from __future__ import annotations

from pathlib import Path

from src.collection.obd_scheduler import ForcePollTrigger
from src.config import CanaryConfig
from tests.app import auth_headers, make_app_client
from tests.configs import EXAMPLE_YAML


def test_trigger_poll_requires_auth(tmp_path: Path) -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    client = make_app_client(tmp_path, config=config)
    resp = client.post("/control/trigger_poll", json={"channels": ["RPM"]})
    assert resp.status_code == 401


def test_trigger_poll_requires_at_least_one_channel(tmp_path: Path) -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    trigger = ForcePollTrigger()
    client = make_app_client(tmp_path, config=config, force_poll_trigger=trigger)
    resp = client.post("/control/trigger_poll", json={"channels": []}, headers=auth_headers())
    assert resp.status_code == 422


def test_trigger_poll_rejects_non_canable_obd_source(tmp_path: Path) -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    config.collection.obd_source = "disabled"
    trigger = ForcePollTrigger()
    client = make_app_client(tmp_path, config=config, force_poll_trigger=trigger)
    resp = client.post("/control/trigger_poll", json={"channels": ["RPM"]}, headers=auth_headers())
    assert resp.status_code == 409


def test_trigger_poll_returns_503_when_collector_not_running(tmp_path: Path) -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    client = make_app_client(tmp_path, config=config)
    resp = client.post("/control/trigger_poll", json={"channels": ["RPM"]}, headers=auth_headers())
    assert resp.status_code == 503


def test_trigger_poll_queues_the_requested_channels(tmp_path: Path) -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    trigger = ForcePollTrigger()
    client = make_app_client(tmp_path, config=config, force_poll_trigger=trigger)
    resp = client.post(
        "/control/trigger_poll",
        json={"channels": ["RPM", "DTC_STORED"]},
        headers=auth_headers(),
    )
    assert resp.status_code == 200
    assert resp.json()["trigger_poll"]["queued_channels"] == ["RPM", "DTC_STORED"]
    assert trigger.take() == frozenset({"RPM", "DTC_STORED"})
