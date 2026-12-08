"""Tests for the `/control/custom-pids` HTTP routes (Task 2.8c)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from tests.app import auth_headers, make_app_client
from tests.configs import isolated_config


def _client(tmp_path: Path) -> tuple[TestClient, Path]:
    (tmp_path / "storage" / "2026-05-17T120000").mkdir(parents=True)
    custom_pids_path = tmp_path / "custom_pids.yaml"
    config = isolated_config(tmp_path, daemon={"custom_pids": custom_pids_path})
    return make_app_client(tmp_path, config=config), custom_pids_path


_OIL_PRESS = {
    "name": "OIL_PRESS",
    "display_name": "Oil pressure",
    "mode": 0x22,
    "pid": 0x1234,
    "formula": "A * 0.5",
    "unit": "psi",
}


def test_get_custom_pids_empty_when_no_file(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    resp = client.get("/control/custom-pids", headers=auth_headers())
    assert resp.status_code == 200
    assert resp.json() == {"custom_pids": [], "count": 0}


def test_get_custom_pids_requires_auth(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    resp = client.get("/control/custom-pids")
    assert resp.status_code == 401


def test_post_custom_pids_requires_auth(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    resp = client.post("/control/custom-pids", json=_OIL_PRESS)
    assert resp.status_code == 401


def test_post_and_get_custom_pid(tmp_path: Path) -> None:
    client, path = _client(tmp_path)
    resp = client.post("/control/custom-pids", headers=auth_headers(), json=_OIL_PRESS)
    assert resp.status_code == 201
    body = resp.json()["custom_pid"]
    assert body["name"] == "OIL_PRESS"
    assert path.exists()

    got = client.get("/control/custom-pids", headers=auth_headers())
    assert got.status_code == 200
    listed = got.json()
    assert listed["count"] == 1
    assert listed["custom_pids"][0]["name"] == "OIL_PRESS"


def test_post_custom_pid_write_mode_rejected(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    bad = {**_OIL_PRESS, "mode": 0x2E}
    resp = client.post("/control/custom-pids", headers=auth_headers(), json=bad)
    assert resp.status_code == 400


def test_post_custom_pid_duplicate_name_rejected(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    first = client.post("/control/custom-pids", headers=auth_headers(), json=_OIL_PRESS)
    assert first.status_code == 201
    dupe = client.post("/control/custom-pids", headers=auth_headers(), json=_OIL_PRESS)
    assert dupe.status_code == 400


def test_post_custom_pid_bad_formula_rejected(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    bad = {**_OIL_PRESS, "formula": "__import__('os')"}
    resp = client.post("/control/custom-pids", headers=auth_headers(), json=bad)
    assert resp.status_code == 400


def test_delete_custom_pid(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    client.post("/control/custom-pids", headers=auth_headers(), json=_OIL_PRESS)
    resp = client.delete("/control/custom-pids/OIL_PRESS", headers=auth_headers())
    assert resp.status_code == 200
    assert resp.json() == {"name": "OIL_PRESS", "deleted": True}
    got = client.get("/control/custom-pids", headers=auth_headers())
    assert got.json()["count"] == 0


def test_delete_custom_pid_requires_auth(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    resp = client.delete("/control/custom-pids/OIL_PRESS")
    assert resp.status_code == 401


def test_delete_missing_custom_pid_404(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    resp = client.delete("/control/custom-pids/NOPE", headers=auth_headers())
    assert resp.status_code == 404


_TORQUE_CSV = (
    "Name,ShortName,ModeAndPID,Equation,Min Value,Max Value,Units,Header\n"
    "Oil Temp,OIL_TEMP,220F40,A-40,,,C,\n"
    "Boost,BOOST,220F41,(A*256+B)/10,,,kPa,\n"
)


def test_post_custom_pids_import(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    resp = client.post(
        "/control/custom-pids/import",
        headers=auth_headers(),
        json={"csv_text": _TORQUE_CSV},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["added_count"] == 2
    assert {p["name"] for p in body["added"]} == {"OIL_TEMP", "BOOST"}
    assert body["warnings"] == []

    got = client.get("/control/custom-pids", headers=auth_headers())
    assert got.json()["count"] == 2


def test_post_custom_pids_import_requires_auth(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    resp = client.post("/control/custom-pids/import", json={"csv_text": _TORQUE_CSV})
    assert resp.status_code == 401


def test_post_custom_pids_import_skips_duplicate(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    client.post(
        "/control/custom-pids",
        headers=auth_headers(),
        json={**_OIL_PRESS, "name": "OIL_TEMP"},
    )
    resp = client.post(
        "/control/custom-pids/import",
        headers=auth_headers(),
        json={"csv_text": _TORQUE_CSV},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["added_count"] == 1
    assert any("already exists" in w for w in body["warnings"])


def test_post_custom_pids_import_bad_csv_text_rejected(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    resp = client.post("/control/custom-pids/import", headers=auth_headers(), json={"csv_text": ""})
    assert resp.status_code == 422
