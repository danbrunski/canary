"""W10 C3: the flash control surface.

What the routes must do is mostly about what they refuse. The job itself is
tested in ``tests/test_ecu_flash_job.py``; here the claims are that an install
which cannot flash says *why* rather than 404ing, that the operator's two
confirmations cannot be omitted, and that a refusal names every cause.
"""

from __future__ import annotations

import inspect
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.collection import tuning_profile
from src.config import CanaryConfig, EcuFlashConfig
from src.control.audit import ControlAuditLogger
from src.control.ecu_flash_job import EcuFlashJob
from src.control.flash_wear import FlashWearLedger
from src.dashboard.api import create_app
from src.dashboard.routes import ecu_flash as ecu_flash_routes
from src.dashboard.routes.ecu_flash import (
    FLASH_MUTATION_ROUTES,
    EcuFlashRequest,
    build_flash_job,
    flash_unavailable_reason,
    register_ecu_flash_routes,
)
from src.features.bus_freshness import EcmHeard
from src.vehicle.tune_revisions import RegistryConflictError
from tests.app import TOKEN, auth_headers
from tests.configs import daemon_test_config

SHA = "a" * 64


def _app(tmp_path: Path, **flash: Any) -> tuple[FastAPI, CanaryConfig]:
    config = daemon_test_config(tmp_path)
    config.collection.storage_path.mkdir(parents=True, exist_ok=True)
    if flash:
        config.ecu_flash = EcuFlashConfig(**flash)
    app = create_app(
        config,
        anomalies_dir=tmp_path / "anomalies",
        control_token=TOKEN,
        audit_logger=ControlAuditLogger(tmp_path / "audit.jsonl"),
    )
    return app, config


def _client(tmp_path: Path, **flash: Any) -> tuple[TestClient, CanaryConfig]:
    app, config = _app(tmp_path, **flash)
    return TestClient(app), config


def test_an_install_with_no_kernel_says_so_instead_of_404ing(tmp_path: Path) -> None:
    client, _config = _client(tmp_path)
    reply = client.get("/control/ecu/flash", headers=auth_headers())
    assert reply.status_code == 200
    body = reply.json()
    assert body["status"] == "unavailable"
    assert "ecu_flash.kernel_path" in body["detail"]
    assert body["preconditions"] == []


def test_starting_a_flash_on_such_an_install_is_refused_with_the_reason(
    tmp_path: Path,
) -> None:
    client, _config = _client(tmp_path)
    reply = client.post(
        "/control/ecu/flash",
        headers=auth_headers(),
        json={"image_sha256": SHA, "confirm_image_sha256": SHA, "confirm_ecu": "1ZS02C"},
    )
    assert reply.status_code == 409
    assert "cannot flash" in reply.json()["detail"]


def test_a_configured_install_with_no_entry_provider_names_that_instead(tmp_path: Path) -> None:
    # Two different reasons an install cannot flash, and they need different
    # fixes: an unconfigured kernel versus the bootloader entry that needs the
    # GPL kernel's encryption and the ECU keyset, neither of which is in the
    # repository.
    kernel = tmp_path / "npk.bin"
    kernel.write_bytes(b"\x00" * 16)
    import hashlib

    config = daemon_test_config(tmp_path)
    config.ecu_flash = EcuFlashConfig(
        kernel_path=kernel, kernel_sha256=hashlib.sha256(kernel.read_bytes()).hexdigest()
    )
    reason = flash_unavailable_reason(config, None)
    assert reason is not None
    assert "kernel-entry provider" in reason
    assert "SecurityAccess" in reason
    assert flash_unavailable_reason(config, object()) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "body",
    [
        {"image_sha256": SHA},  # neither confirmation
        {"image_sha256": SHA, "confirm_image_sha256": SHA},  # no ECU
        {"image_sha256": SHA, "confirm_ecu": "1ZS02C"},  # no image confirmation
        {"image_sha256": SHA, "confirm_image_sha256": SHA, "confirm_ecu": ""},  # empty ECU
        {"image_sha256": "nope", "confirm_image_sha256": SHA, "confirm_ecu": "x"},  # not a sha
    ],
)
def test_the_operator_confirmations_cannot_be_omitted(tmp_path: Path, body: dict[str, Any]) -> None:
    client, _config = _client(tmp_path)
    reply = client.post("/control/ecu/flash", headers=auth_headers(), json=body)
    assert reply.status_code == 422, reply.text


def test_the_flash_routes_need_the_control_token(tmp_path: Path) -> None:
    client, _config = _client(tmp_path)
    assert client.get("/control/ecu/flash").status_code in {401, 403}
    assert client.post("/control/ecu/flash", json={}).status_code in {401, 403}
    assert client.get("/control/ecu/flash/history").status_code in {401, 403}


def test_the_history_reads_the_sidecars_newest_first(tmp_path: Path) -> None:
    client, config = _client(tmp_path)
    directory = config.daemon.flash_jobs_dir
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "flash-20261227T100000Z.json").write_text(json.dumps({"ok": True, "n": 1}))
    (directory / "flash-20261228T100000Z.json").write_text(json.dumps({"ok": False, "n": 2}))
    (directory / "flash-20261228T110000Z.json").write_text("{ not json")

    attempts = client.get("/control/ecu/flash/history", headers=auth_headers()).json()["attempts"]
    assert [a.get("n", a.get("detail")) for a in attempts] == [
        "unreadable sidecar flash-20261228T110000Z.json",
        2,
        1,
    ]


def test_the_history_of_an_install_that_never_flashed_is_empty(tmp_path: Path) -> None:
    client, _config = _client(tmp_path)
    assert client.get("/control/ecu/flash/history", headers=auth_headers()).json() == {
        "attempts": []
    }


def test_there_is_no_cancel_route(tmp_path: Path) -> None:
    """A flash is interruptible only in the way that bricks an ECU."""
    app, _config = _app(tmp_path)
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/control/ecu/flash/cancel" not in paths
    assert set(FLASH_MUTATION_ROUTES) <= paths


# -- naming a program write (W10.E) -------------------------------------------
# A whole_image flash writes erase sectors a calibration flash cannot reach, so
# the request names it twice, as it already names the image twice.


@pytest.mark.parametrize(
    "body",
    [
        # asked for, but not confirmed
        {
            "image_sha256": SHA,
            "confirm_image_sha256": SHA,
            "confirm_ecu": "1ZS02C",
            "operation": "whole_image",
        },
        # confirmed as the other operation
        {
            "image_sha256": SHA,
            "confirm_image_sha256": SHA,
            "confirm_ecu": "1ZS02C",
            "operation": "whole_image",
            "confirm_operation": "active_calibration",
        },
    ],
)
def test_a_whole_image_flash_must_be_confirmed_as_one(tmp_path: Path, body: dict[str, Any]) -> None:
    client, _config = _client(tmp_path)
    reply = client.post("/control/ecu/flash", headers=auth_headers(), json=body)
    assert reply.status_code == 422, reply.text


@pytest.mark.parametrize("rehearsal", [None, True])
def test_only_a_request_that_says_rehearsal_is_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rehearsal: bool | None
) -> None:
    client, _config = _client(tmp_path, **_enterable(tmp_path, monkeypatch, []))
    started: list[dict[str, Any]] = []

    def start(_self: EcuFlashJob, **kw: Any) -> dict[str, Any]:
        started.append(kw)
        return {}

    monkeypatch.setattr(EcuFlashJob, "start", start)
    body: dict[str, Any] = {
        "image_sha256": SHA,
        "confirm_image_sha256": SHA,
        "confirm_ecu": "1ZS02C",
    }
    if rehearsal is not None:
        body["rehearsal"] = rehearsal
    reply = client.post("/control/ecu/flash", headers=auth_headers(), json=body)
    assert reply.status_code == 202, reply.text
    assert [kw["rehearsal"] for kw in started] == [rehearsal is True]


def test_an_unknown_operation_is_refused(tmp_path: Path) -> None:
    client, _config = _client(tmp_path)
    reply = client.post(
        "/control/ecu/flash",
        headers=auth_headers(),
        json={
            "image_sha256": SHA,
            "confirm_image_sha256": SHA,
            "confirm_ecu": "1ZS02C",
            "operation": "everything",
        },
    )
    assert reply.status_code == 422, reply.text


def test_a_calibration_flash_needs_no_operation_field(tmp_path: Path) -> None:
    """The default is the operation that cannot change which program runs, so
    the routine tuning request is unchanged by any of this. It gets as far as
    the install's own refusal (no entry provider), not a validation error."""
    client, _config = _client(tmp_path)
    reply = client.post(
        "/control/ecu/flash",
        headers=auth_headers(),
        json={"image_sha256": SHA, "confirm_image_sha256": SHA, "confirm_ecu": "1ZS02C"},
    )
    assert reply.status_code != 422, reply.text


def test_the_job_resolves_the_map_for_the_module_not_the_active_profile() -> None:
    """The bug this caught: `map_for_calibration` existed, was tested, and the
    route still loaded `load_rom_map(profile)`.

    Those are the same map on the truck and only on the truck. The bench ECM is
    its own profile with its own VIN, and a module converted between programs
    reports a different calibration before and after -- so a job wired to the
    active profile's map can put a program on a module and then refuse to take
    it back off. Pinned on the source because the alternative is standing up a
    fully configured flash install to observe one lambda.
    """
    source = inspect.getsource(build_flash_job)
    assert "map_for_calibration" in source
    assert "load_rom_map(profile)" not in source


def _enterable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revisions: list[str]) -> Any:
    """Flash config whose provider loads, over a tune history of ``revisions``."""
    import hashlib

    from src.dashboard.routes import ecu_flash as routes

    kernel = tmp_path / "npk.bin"
    kernel.write_bytes(b"\x00" * 16)
    history = SimpleNamespace(revisions=[SimpleNamespace(revision=name) for name in revisions])
    monkeypatch.setattr(routes, "active_registry", lambda _config: history)
    monkeypatch.setattr(routes, "load_entry_provider", lambda _flash, _config: lambda *_a: None)
    return {
        "kernel_path": kernel,
        "kernel_sha256": hashlib.sha256(kernel.read_bytes()).hexdigest(),
        "entry_provider": "canary_rw_fake:build",
    }


def test_a_vehicle_with_no_flash_recipe_still_gets_a_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.dashboard.routes import ecu_flash as routes

    def missing(*_args: object, **_kwargs: object) -> Any:
        raise FileNotFoundError("no platform has a rom_flash.yaml")

    flash = _enterable(tmp_path, monkeypatch, ["tune-1"])
    monkeypatch.setattr(routes, "vehicle_data_file", missing)
    client, _config = _client(tmp_path, **flash)
    assert client.get("/control/ecu/flash", headers=auth_headers()).status_code == 200


def test_a_tune_history_that_disagrees_still_gets_a_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2027-01-01: one flash recorded differently in two files stopped the truck's daemon
    at start. It is an alert on /status, and this is where it was raised instead."""
    from src.dashboard.routes import ecu_flash as routes

    def conflict(_config: CanaryConfig) -> Any:
        raise RegistryConflictError("tune-1", tmp_path / "a", tmp_path / "b", ("k",))

    flash = _enterable(tmp_path, monkeypatch, ["tune-1"])
    monkeypatch.setattr(routes, "active_registry", conflict)
    client, _config = _client(tmp_path, **flash)
    assert client.get("/control/ecu/flash", headers=auth_headers()).status_code == 200


def test_the_kline_check_reads_the_file_the_entry_will(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, config = _client(tmp_path, **_enterable(tmp_path, monkeypatch, []))

    def row() -> Any:
        body = client.get("/control/ecu/flash", headers=auth_headers()).json()
        return {c["id"]: c for c in body["preconditions"]}["kline"]

    # The test vehicle is an N50 with no kline.yaml of its own: its platform's.
    assert row() == {"id": "kline", "ok": True, "detail": "K-line facts loaded (ECM 0x10)"}
    config.daemon.kline_profile = tmp_path / "gone" / "kline.yaml"
    assert row()["ok"] is False and "gone/kline.yaml does not exist" in row()["detail"]


def test_the_wear_seed_leaves_out_flashes_the_ledger_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A flash CANary made is in the ledger and in the tune history; counting
    both charged it twice after every restart."""
    from src.dashboard.routes import ecu_flash as routes

    flash = _enterable(tmp_path, monkeypatch, ["old-1", "old-2", "canary-1"])
    recipe = SimpleNamespace(wear=SimpleNamespace(erase_sectors=[8]))
    monkeypatch.setattr(routes, "vehicle_data_file", lambda *_a, **_k: SimpleNamespace(path=None))
    monkeypatch.setattr(routes, "load_flash_recipe", lambda _path, _map: recipe)
    path = daemon_test_config(tmp_path).daemon.flash_jobs_dir / "erase_cycles.json"
    ledger = FlashWearLedger(path)
    ledger.record_erase(8, image_sha256=SHA)
    ledger.note_revision("canary-1")

    _app(tmp_path, **flash)

    assert (ledger.wear(8).seeded, ledger.wear(8).observed) == (2, 1)


def test_the_gate_reads_memory_not_the_files_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The files are flushed every 5 s, which is the gate's own age limit."""
    from datetime import UTC, datetime

    from src.dashboard.routes import ecu_flash as routes

    now = datetime.now(UTC)
    seen = {
        "obd:SPEED": (0.0, now),
        "decoded:VEHICLE_SPEED_2D1": (120.0, now),  # raw counts of 0.1 km/h
        "sensor:SUPPLY_VOLTAGE": (12.6, now),
    }

    def from_disk(*_args: object, **_kw: object) -> Any:
        raise AssertionError("read the files with a live source present")

    monkeypatch.setattr(routes, "read_latest_per_channel", from_disk)
    rows = routes._gated_rows(
        daemon_test_config(tmp_path), SimpleNamespace(latest_observation=seen.get)
    )
    assert {f"{r['source']}:{r['channel']}" for r in rows} == set(seen)
    decoded = [r for r in rows if r["source"] == "decoded"]
    speed, age = routes._speed_from_rows(decoded, now=now)
    assert speed == pytest.approx(12.0)
    assert age == 0.0


def test_a_repair_must_be_confirmed_and_attested() -> None:
    """Both, and neither has a default: a repair is a program write whose
    stationary check is the operator's word rather than a measurement."""
    body: dict[str, Any] = {
        "image_sha256": "a" * 64,
        "confirm_image_sha256": "a" * 64,
        "confirm_ecu": "1ZS44A00000",
        "operation": "repair",
    }
    with pytest.raises(ValidationError, match="confirm_operation"):
        EcuFlashRequest(**body)
    with pytest.raises(ValidationError, match="stationary_attested_by"):
        EcuFlashRequest(**body, confirm_operation="repair")
    request = EcuFlashRequest(
        **body, confirm_operation="repair", stationary_attested_by="parked, key on"
    )
    assert request.operation == "repair"
    assert request.stationary_attested_by == "parked, key on"


def test_only_a_repair_may_attest() -> None:
    for operation in ("active_calibration", "whole_image"):
        with pytest.raises(ValidationError, match="only accepted by a repair"):
            EcuFlashRequest(
                image_sha256="a" * 64,
                confirm_image_sha256="a" * 64,
                confirm_ecu="1ZS44A00000",
                operation=operation,
                confirm_operation=operation,
                stationary_attested_by="parked, key on",
            )


def test_the_route_passes_the_attestation_to_the_job() -> None:
    """A dropped argument here would turn every repair into a refusal, since
    the job treats an empty attestation as "not attested"."""
    source = inspect.getsource(register_ecu_flash_routes)
    assert "stationary_attested_by=request.stationary_attested_by" in source


def test_the_status_says_a_repair_is_owed_and_toward_which_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repair has to name the image, so it must be readable without a shell
    on the Pi."""
    from src.control.ecu_flash_job import UnverifiedWrite

    client, config = _client(tmp_path, **_enterable(tmp_path, monkeypatch, []))
    assert client.get("/control/ecu/flash", headers=auth_headers()).json()["repair_owed"] is None

    UnverifiedWrite(config.daemon.flash_jobs_dir).mark(
        (15, 8), image_sha256=SHA, at="2026-12-29T00:00Z", whole_flash=False
    )
    assert client.get("/control/ecu/flash", headers=auth_headers()).json()["repair_owed"] == {
        "image_sha256": SHA,
        "sectors": [8, 15],
        "whole_flash": False,
    }


def test_a_repair_reads_the_image_through_the_map_that_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ROM library as the route wires it: ``None`` when no map names the
    image, never the active profile's map standing in for one."""
    from src.analysis.rom_map import load_rom_map
    from tests.rom_fixtures import PROFILE

    app, _config = _app(tmp_path, **_enterable(tmp_path, monkeypatch, []))
    profile = app.state.rom_library.profile_dir
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "rom_map.yaml").write_text((PROFILE / "rom_map.yaml").read_text())
    rom_map = load_rom_map(PROFILE)
    image = bytearray(b"\xff" * rom_map.image_size)
    map_for_image = app.state.ecu_flash_job._map_for_image
    assert map_for_image(bytes(image)) is None

    ours = rom_map.calibration_ids[0].encode()
    at = rom_map.calibration_id.offset
    image[at : at + len(ours)] = ours
    found = map_for_image(bytes(image))
    assert found is not None and found.calibration_ids == rom_map.calibration_ids


def test_the_status_warns_when_the_library_holds_no_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The library as the route wires it, and a warning beside the preconditions
    rather than among them: it refuses nothing."""
    app, _config = _app(tmp_path, **_enterable(tmp_path, monkeypatch, []))
    job = app.state.ecu_flash_job
    assert job._forget_calibration is tuning_profile.forget_ecu_calibration_id
    job._ecu_calibration_id = lambda: "1ZS44A00000"
    status = TestClient(app).get("/control/ecu/flash", headers=auth_headers()).json()
    backup, eeprom = status["warnings"]
    assert "no intact backup of an ECU reporting 1ZS44A00000" in backup
    assert "no copy of this ECM's EEPROM" in eeprom and status["eeprom_copy"] is False
    assert status["backup"]["sha256"] is None
    assert not any("backup" in check["detail"] for check in status["preconditions"])


def test_an_unreadable_wear_ledger_does_not_take_the_dashboard_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ledger is read while the app is built. The flash row says what is wrong."""
    path = daemon_test_config(tmp_path).daemon.flash_jobs_dir / "erase_cycles.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ torn")

    client, _config = _client(tmp_path, **_enterable(tmp_path, monkeypatch, []))

    body = client.get("/control/ecu/flash", headers=auth_headers()).json()
    row = {c["id"]: c for c in body["preconditions"]}["flash_wear"]
    assert row["ok"] is False and str(path) in row["detail"]
    assert path.read_text() == "{ torn"


def test_a_recorded_flash_carries_the_fingerprint_the_ecu_will_report(tmp_path: Path) -> None:
    """So a later flash nobody recorded reads as unknown, not as this one."""
    from src.dashboard.routes.ecu_flash import _record
    from src.vehicle.profiles import active_registry
    from src.vehicle.tune_revisions import TuneRevision
    from tests.configs import isolated_config

    config = isolated_config(tmp_path)
    image = bytes(range(256)) * 0x100

    class _Library:
        def image(self, sha: str) -> bytes:
            if sha != "a" * 64:
                raise KeyError(sha)
            return image

    library: Any = _Library()
    for name, day, sha in (("kept", 1, "a" * 64), ("not-in-the-library", 2, "b" * 64)):
        flashed = datetime(2099, 1, day, tzinfo=UTC)
        _record(config, library, TuneRevision(revision=name, flashed_at=flashed, image_sha256=sha))
    registry = active_registry(config)
    assert registry is not None
    recorded = {r.revision: r.fingerprint for r in registry.revisions}
    assert recorded["kept"] == image[0x9598:0x95A4].hex()
    assert "not-in-the-library" in recorded and recorded["not-in-the-library"] is None

    # The same tune flashed again is the newest entry, not a refused duplicate.
    again = datetime(2099, 1, 3, 4, 5, 6, tzinfo=UTC)
    name = _record(config, library, TuneRevision(revision="kept", flashed_at=again))
    assert name == "kept (2099-01-03 04:05:06)"
    registry = active_registry(config)
    assert registry is not None
    assert [r.revision for r in registry.revisions][-1] == name


def test_an_unnamed_flash_takes_the_images_name_in_the_library() -> None:
    from src.dashboard.routes.ecu_flash import _library_name

    entries: dict[str, dict[str, Any]] = {
        "a" * 64: {"label": "Two richer", "filename": "x.bin"},
        "b" * 64: {"label": None, "filename": "ZS44A-Tuned-20261228-2.OsirisROM"},
        "c" * 64: {"label": None, "filename": None},
    }

    class _Library:
        def entry(self, sha: str) -> dict[str, Any]:
            return entries[sha]

    library: Any = _Library()
    named = [_library_name(library, letter * 64) for letter in "abcd"]
    assert named == ["Two richer", "ZS44A-Tuned-20261228-2", "c" * 12, "d" * 12]


def test_the_key_off_owed_after_a_flash_is_reported_and_watched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = daemon_test_config(tmp_path)
    config.collection.storage_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ecu_flash_routes, "build_flash_job", lambda app, ctx: _IdleJob())
    app = create_app(
        config,
        anomalies_dir=tmp_path / "anomalies",
        control_token=TOKEN,
        audit_logger=ControlAuditLogger(tmp_path / "audit.jsonl"),
        live_source=SimpleNamespace(ecm_heard=EcmHeard()),
    )
    with TestClient(app) as client:

        def owed() -> Any:
            return client.get("/control/ecu/flash", headers=auth_headers()).json()["key_off_owed"]

        assert owed() is None
        app.state.key_off_owed.mark("2027-01-01T22:36:11+00:00")
        assert owed()["message"].startswith("Turn the key off for a minute")
        assert any(thread.name == "key-off-owed" for thread in threading.enumerate())
    assert not any(thread.name == "key-off-owed" for thread in threading.enumerate())


class _IdleJob:
    def state(self) -> dict[str, Any]:
        return {"status": "idle"}

    def preconditions(self) -> list[dict[str, Any]]:
        return []

    def backup(self) -> dict[str, Any]:
        return {"sha256": None, "warnings": []}

    def eeprom_copy(self) -> None:
        return None

    def warnings(self, _backup: dict[str, Any]) -> list[str]:
        return []

    def repair_owed(self) -> None:
        return None
