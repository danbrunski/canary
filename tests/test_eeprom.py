"""Reading the ECM's EEPROM (W14): it cannot write, it hands the ECM back, it tells the VIN
to nobody. Every chip here is made up, but for one test that needs the bench ECM's."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import can
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.analysis import eeprom as ee
from src.collection import private_traffic, tx_gate
from src.control import eeprom_read as er
from src.control.ecm_read_guard import VehicleReading
from src.control.eeprom_job import EepromJob, EepromReadRefusedError
from src.control.eeprom_store import (
    EepromCopyDamagedError,
    EepromCopyNotFoundError,
    EepromStore,
)
from src.dashboard.routes.eeprom import register_eeprom_routes
from src.mcp_server.audit import MCPAuditLogger
from src.mcp_server.tools import eeprom as mcp_read
from src.mcp_server.write_tools import eeprom as mcp_write
from src.paths import DATA_DIR
from src.vehicle.platforms import VehicleDataFile
from src.yaml_load import load_yaml
from tests.app import auth_headers
from tests.app_context import bare_context
from tests.configs import isolated_config
from tests.eeprom_builders import (
    COUNTERS,
    READING,
    RECIPE_PATH,
    VIN,
    EepromBus,
    recipe,
    set_records,
    synthetic_chip,
)

PROFILE = DATA_DIR / "nissan-xterra-2008"
#: The bench ECM's chip. It holds a VIN, so it is outside Git and nothing of it is printed.
BENCH_COPY = Path.home() / "canary-data" / "ecu-eeprom" / "bench-canary-0750-20261229.bin"
CHIP = synthetic_chip()
RECIPE = recipe()


@pytest.fixture(autouse=True)
def free_ecm() -> Iterator[None]:
    def clean() -> None:
        tx_gate.reset_ecm_session_claims()
        tx_gate.set_passive(False, source="test")
        private_traffic.reset()

    clean()
    yield
    clean()


@dataclasses.dataclass
class Rig:
    job: EepromJob
    bus: EepromBus
    recipe_path: Path
    events: list[tuple[str, str, dict[str, Any]]]
    reading: VehicleReading = READING
    capture: str | None = None
    opened: int = 0

    def run(self) -> dict[str, Any]:
        self.job.start()
        assert self.job.wait(20)
        return self.job.state()

    @property
    def copies(self) -> list[dict[str, Any]]:
        return self.job.store.entries()


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    path = tmp_path / ee.EEPROM_FILE
    path.write_text(yaml.safe_dump(json.loads(RECIPE.model_dump_json(by_alias=True))))
    bus = EepromBus()
    events: list[tuple[str, str, dict[str, Any]]] = []

    def open_bus() -> can.BusABC:
        made.opened += 1
        return bus  # type: ignore[return-value]

    job = EepromJob(
        recipe_file=lambda: VehicleDataFile(made.recipe_path, None),
        store=EepromStore(tmp_path / "copies"),
        open_bus=open_bus,
        vehicle=lambda: made.reading,
        capture_active=lambda: made.capture,
        ecu_calibration_id=lambda: "1TEST00000",
        vehicle_vin=lambda: VIN,
        publish=lambda action, result, payload: events.append((action, result, payload)),
        listen_seconds=0.0,
        recheck_seconds=0.0,
    )
    made = Rig(job, bus, path, events)
    yield made
    job.shutdown()


def assert_handed_back(bus: EepromBus) -> None:
    assert bus.session == 0x81
    assert bus.closed
    assert tx_gate.snapshot()["ecm_session_claims"] == {}
    assert private_traffic.snapshot() == {}


# --- it can only read (A1) -------------------------------------------------------------


def test_only_the_three_reads_can_be_built() -> None:
    built = []
    for function in range(256):
        try:
            built.append(er.EepromRead(function, 0).body[0])
        except ValueError as exc:
            assert "does not read the EEPROM" in str(exc)
    assert built == [0x82, 0x92, 0x93]


def test_a_built_request_cannot_be_turned_into_another() -> None:
    request = er.EepromRead(er.READ_BLOCK, 0x20)
    with pytest.raises(dataclasses.FrozenInstanceError):
        request.function = 0x81  # type: ignore[misc]
    with pytest.raises(ValueError, match="does not read the EEPROM"):
        dataclasses.replace(request, function=0x84)
    with pytest.raises(TypeError):
        er._READS[0x84] = (1, 0x100, 2)  # type: ignore[index]


def test_the_requests_are_the_ones_the_bench_ecm_answered() -> None:
    assert er.EepromRead(er.READ_BLOCK, 0x1C0).body == bytes.fromhex("9301c0")
    assert er.EepromRead(er.READ_BYTE, 0x1C1).body == bytes.fromhex("9201c1")
    assert er.EepromRead(er.READ_WORD, 0xE0).body == bytes.fromhex("82e0")
    for function, past in ((0x82, 0x100), (0x92, 0x1000), (0x93, 0x1000), (0x93, -1)):
        with pytest.raises(ValueError, match="not on the chip"):
            er.EepromRead(function, past)


@pytest.mark.parametrize("change", [{"block_request": 0x84}, {"service": 0x3D}])
def test_the_recipe_cannot_ask_for_anything_else(change: dict[str, int]) -> None:
    raw = load_yaml(RECIPE_PATH.read_text())
    raw["read"] |= change
    with pytest.raises(ValidationError):
        ee.EepromRecipe.model_validate(raw)


def test_a_whole_read_sends_sessions_reads_and_mode_09_only(rig: Rig) -> None:
    assert rig.run()["state"] == "done"
    sent = {request[:2] for request in rig.bus.requests}
    assert sent == {b"\x10\x85", b"\x10\xfb", b"\x10\x81", b"\xa0\x93", b"\x09\x08", b"\x09\x02"}


def test_the_three_reads_agree() -> None:
    bus = EepromBus()
    with er.eeprom_session(
        RECIPE,
        open_bus=lambda: bus,  # type: ignore[arg-type, return-value]
        problem=lambda _heard: None,
        listen_seconds=0.0,
    ) as link:
        block = link.read(er.EepromRead(er.READ_BLOCK, 0xA0))
        word = link.read(er.EepromRead(er.READ_WORD, 0x50))
        high, low = (link.read(er.EepromRead(er.READ_BYTE, at)) for at in (0xA0, 0xA1))
    assert block == CHIP[0xA0:0xC0]
    assert block[:2] == word == high + low
    assert_handed_back(bus)


# --- a read (A3) -----------------------------------------------------------------------


def test_a_read_keeps_the_chip_and_hands_the_ecm_back(rig: Rig) -> None:
    held: list[dict[str, Any]] = []
    hidden: list[dict[str, list[str]]] = []

    def note_the_holder(_request: bytes) -> bool:
        held.append(tx_gate.snapshot()["ecm_session_claims"])
        hidden.append(private_traffic.snapshot())
        return True

    rig.bus.on_request = note_the_holder
    state = rig.run()
    assert (state["state"], state["reason"]) == ("done", None)
    assert state["bytes"] == state["bytes_total"] == 2 * 4096
    (copy,) = rig.copies
    assert copy["id"] == state["copy_id"]
    assert rig.job.store.data(copy["id"]) == CHIP
    assert (copy["calibration_id"], copy["this_vehicle"]) == ("1TEST00000", True)
    assert {c["id"]: c["status"] for c in copy["checks"]} == {
        "stored_twice": "pass",
        "monitor_counters": "pass",
        "vin": "pass",
    }
    assert all(set(claims) == {"eeprom_read"} for claims in held)
    # The answers hold the VIN, so the capture running beside it records none of them.
    assert all(ids == {"eeprom_read": ["0x7E0", "0x7E8"]} for ids in hidden)
    assert_handed_back(rig.bus)


def test_mode_09_is_asked_in_the_normal_session(rig: Rig) -> None:
    """In session 0xFB the ECM refuses it."""
    rig.run()
    requests = rig.bus.requests
    assert requests.index(b"\x10\x81") < requests.index(b"\x09\x08") < requests.index(b"\x09\x02")


def test_two_reads_that_differ_keep_nothing(rig: Rig) -> None:
    seen: set[int] = set()

    def flicker(at: int, data: bytes) -> bytes:
        if at == 0x40 and at in seen:
            return bytes([data[0] ^ 1]) + data[1:]
        seen.add(at)
        return data

    rig.bus.on_block = flicker
    state = rig.run()
    assert state["state"] == "failed"
    assert state["reason"] == (
        "the two reads differ in 1 bytes, the first at 0x040; nothing was kept"
    )
    assert rig.copies == [] and not list(rig.job.store.root.glob("*"))
    assert_handed_back(rig.bus)


def test_a_lapsed_session_is_entered_again(rig: Rig) -> None:
    refused = 0

    def lapse(request: bytes) -> bool | int:
        nonlocal refused
        if request == bytes.fromhex("a0930400") and refused < 2:
            refused += 1
            rig.bus.session = 0x81
            return 0x80
        return True

    rig.bus.on_request = lapse
    assert rig.run()["state"] == "done"
    assert rig.job.store.data(rig.copies[0]["id"]) == CHIP


def test_every_block_renews_the_turn(rig: Rig) -> None:
    """A read longer than the turn's own limit must not have polling start under it."""
    ends: list[float] = []

    def note(_at: int, data: bytes) -> bytes:
        until = tx_gate._claims["eeprom_read"].until
        assert until is not None
        ends.append(until)
        return data

    rig.bus.on_block = note
    assert rig.run()["state"] == "done"
    assert len(set(ends)) >= 2 * len(CHIP) // 32  # a block asked for twice renews once


def test_a_lost_answer_is_asked_for_again(rig: Rig) -> None:
    lost: set[bytes] = set()

    def lose_once(request: bytes) -> bool:
        if request[:1] != b"\xa0" or request in lost or len(lost) == 5:
            return True
        lost.add(request)
        return False

    rig.bus.on_request = lose_once
    assert rig.run()["state"] == "done"
    assert len(lost) == 5


def test_a_refusal_ends_the_read_and_is_named(rig: Rig) -> None:
    rig.bus.on_request = lambda request: 0x31 if request[:1] == b"\xa0" else True
    state = rig.run()
    assert state["state"] == "failed"
    assert "refused with 0x31 (requestOutOfRange)" in state["reason"]
    assert sum(request[:1] == b"\xa0" for request in rig.bus.requests) == 1
    assert_handed_back(rig.bus)


def test_the_key_turned_off_ends_the_read(rig: Rig) -> None:
    rig.bus.on_request = lambda _request: len(rig.bus.requests) < 60
    state = rig.run()
    assert state["state"] == "failed"
    assert "the ECM stopped answering (key off?)" in state["reason"]
    assert rig.copies == []
    assert tx_gate.snapshot()["ecm_session_claims"] == {}


# --- what stops one ----------------------------------------------------------------------


def _capture(rig: Rig) -> None:
    rig.capture = "capture profile 'tuning' is active"


def _drive(rig: Rig) -> None:
    rig.reading = dataclasses.replace(READING, state="engine_running", broadcast_rpm=700.0)


def _no_recipe(rig: Rig) -> None:
    rig.recipe_path = rig.recipe_path.with_name("absent.yaml")


REFUSALS: list[tuple[Callable[[Rig], object], str]] = [
    (_capture, "capture profile 'tuning' is active; the read pauses all polling"),
    (_drive, "engine"),
    (_no_recipe, "CANary does not know how to read this vehicle's EEPROM"),
    (lambda _: tx_gate.claim_ecm_session("ecu_flash"), "the ECM session is held by ecu_flash"),
    (lambda _: tx_gate.claim_ecm_session("rom_backup"), "the ECM session is held by rom_backup"),
    (lambda _: tx_gate.claim_ecm_session("foreign"), "another tester holds the ECM session"),
    (lambda _: tx_gate.set_passive(True, source="scan tool"), "passive mode is armed (source scan"),
]


@pytest.mark.parametrize(("arrange", "why"), REFUSALS)
def test_a_read_that_may_not_start_names_what_is_in_the_way(
    rig: Rig, arrange: Callable[[Rig], object], why: str
) -> None:
    arrange(rig)
    with pytest.raises(EepromReadRefusedError) as refused:
        rig.job.start()
    assert why in str(refused.value)
    state = rig.job.state()
    assert (state["state"], state["can_start"]) == ("refused", False)
    assert why in state["blocked_by"]
    assert rig.opened == 0 and rig.bus.requests == []


INTERRUPTIONS: list[tuple[Callable[[Rig], object], str]] = [
    (_capture, "started during the read"),
    (_drive, "the engine started during the read"),
    (lambda _: tx_gate.claim_ecm_session("foreign"), "the ECM session was taken by foreign"),
    (lambda _: tx_gate.set_passive(True, source="scan tool"), "passive mode was armed"),
    (lambda rig: rig.bus.another_tester(0x7DF), "another tester transmitted on CAN (id 0x7DF)"),
    (lambda rig: rig.job._stopping.set(), "the daemon is shutting down"),
]


@pytest.mark.parametrize(("happens", "why"), INTERRUPTIONS)
def test_what_happens_during_a_read_ends_it(
    rig: Rig, happens: Callable[[Rig], object], why: str
) -> None:
    def halfway(_request: bytes) -> bool:
        if len(rig.bus.requests) == 100:
            happens(rig)
        return True

    rig.bus.on_request = halfway
    state = rig.run()
    assert state["state"] == "failed"
    assert why in state["reason"]
    assert rig.copies == []
    assert len(rig.bus.requests) < 110
    assert "eeprom_read" not in tx_gate.snapshot()["ecm_session_claims"]


def test_a_rom_backup_saves_a_copy_too(rig: Rig) -> None:
    """However the backup was started. What stops the copy is in its state, and stops nothing."""
    rig.capture = "a tuning drive"
    rig.job.start_after_backup()
    assert rig.job.state()["state"] == "refused" and rig.copies == []
    rig.capture = None
    rig.job.start_after_backup()
    assert rig.job.wait(20) and len(rig.copies) == 1
    rig.recipe_path.unlink()
    rig.job.start_after_backup()
    assert rig.job.state()["state"] == "done"  # nothing to say about a vehicle without a recipe


def test_the_backup_is_refused_while_the_eeprom_is_read() -> None:
    """The holder is known to the gate, so everything that asks it is told by name."""
    tx_gate.claim_ecm_session("eeprom_read")
    assert tx_gate.ecm_session_owner() == "eeprom_read"
    assert tx_gate.is_passive()


# --- the answers are known (C1, C2) --------------------------------------------------------


def answer(values: list[int]) -> bytes:
    return bytes([len(values)]) + b"".join(v.to_bytes(2, "big") for v in values)


def test_the_counters_name_their_records() -> None:
    check = ee.check_monitor_counters(CHIP, RECIPE, answer(COUNTERS), "")
    assert check["status"] == "pass"
    assert check["found"]["OBDCOND"] == ["0x57"] and check["found"]["IGNCNTR"] == ["0x58"]
    assert len(check["found"]) == 16


@pytest.mark.parametrize("k", range(16))
def test_one_other_counter_fails_the_check(k: int) -> None:
    other = [*COUNTERS]
    other[k] = 999
    check = ee.check_monitor_counters(CHIP, RECIPE, answer(other), "")
    assert check["status"] == "fail"
    assert check["detail"] == f"not in records 0x57-0x69: {ee.IN_USE_COUNTERS[k]}"


def test_two_counters_may_be_one_record() -> None:
    """The bench ECM keeps the catalysts' "could have run" once for both banks: its Mode 09
    answers the same number twice, and one record holds it."""
    check = ee.check_monitor_counters(CHIP, RECIPE, answer([101, 101]), "")
    assert check["status"] == "pass"
    assert check["found"]["OBDCOND"] == check["found"]["IGNCNTR"] == ["0x57"]


@pytest.mark.parametrize(
    ("reply", "why"),
    [
        (None, "it was silent"),
        (answer([0] * 16), "every counter the ECM answers is 0, which proves nothing"),
        (b"", "0 bytes is not a list of counters"),
        (answer(COUNTERS)[:-1], "32 bytes is not a list of counters"),
    ],
)
def test_counters_that_say_nothing_are_not_a_pass(reply: bytes | None, why: str) -> None:
    check = ee.check_monitor_counters(CHIP, RECIPE, reply, "it was silent")
    assert check["status"] == "not_asked"
    assert why in check["detail"]


def test_the_vin_check_says_which_way_it_went_and_no_vin() -> None:
    other = "2CANARYTESTVEH123"
    same = b"\x01" + VIN.encode()
    blank = set_records(CHIP, dict.fromkeys(range(0xE0, 0xE9), 0xFFFF))
    checks = [
        ee.check_vin(CHIP, RECIPE, same, ""),
        ee.check_vin(CHIP, RECIPE, b"\x01" + other.encode(), ""),
        ee.check_vin(blank, RECIPE, same, ""),
        ee.check_vin(CHIP, RECIPE, None, "it was silent"),
    ]
    assert [c["status"] for c in checks] == ["pass", "fail", "fail", "not_asked"]
    assert VIN not in json.dumps(checks) and other not in json.dumps(checks)


@pytest.mark.parametrize("record", [0, 1, 2, 3, 4, 0x71, 0x78, 0x7C, 0x72])
def test_a_record_that_disagrees_with_its_second_copy_is_named(record: int) -> None:
    word = int.from_bytes(CHIP[2 * record : 2 * record + 2], "big")
    assert ee.check_stored_twice(CHIP, RECIPE)["status"] == "pass"
    check = ee.check_stored_twice(set_records(CHIP, {record: word ^ 0x0100}), RECIPE)
    assert check["status"] == "fail"
    assert f"0x{record:02X}" in check["detail"]


def test_a_failed_check_is_said_and_the_copy_is_kept(rig: Rig) -> None:
    rig.bus.vin, rig.bus.counters = b"2CANARYTESTVEH123", None
    assert rig.run()["state"] == "done"
    checks = {c["id"]: c for c in rig.copies[0]["checks"]}
    assert checks["vin"]["status"] == "fail"
    assert checks["monitor_counters"]["status"] == "not_asked"
    assert "refused" in checks["monitor_counters"]["detail"]


# --- a copy in words (B2's needs) ------------------------------------------------------------


def rows(decoded: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["records"]: row for row in (*decoded["records"], *decoded["unknown"])}


def test_a_copy_in_words() -> None:
    found = rows(ee.decode(CHIP, RECIPE))
    assert found["0x00"]["value"] == 120 and found["0x00"]["confidence"] == "confirmed"
    assert found["0x53-0x54"]["value"] == pytest.approx(131088 / 2548, rel=1e-5)
    assert (found["0x53-0x54"]["unit"], found["0x53-0x54"]["confidence"]) == ("km", "inferred")
    speed = found["0x12-0x1B"]["fields"][0]
    assert (speed["unit"], speed["values"][:2]) == ("km/h", [40, 120])
    assert len(speed["values"]) == 20
    assert found["0x78"]["raw"] == [120 ^ 0xFFFF]
    assert "stored again" in found["0x78"]["name"]


def test_an_unknown_record_is_shown_raw_and_none_is_left_out() -> None:
    decoded = ee.decode(CHIP, RECIPE)
    (unknown,) = decoded["unknown"]
    assert (unknown["records"], unknown["raw"], unknown["name"]) == ("0x07", [77], None)
    covered = [
        r
        for row in rows(decoded).values()
        for r in range(row["first"], row["first"] + row["count"])
    ]
    for run in decoded["blank"]:
        first, _, last = run.partition("-")
        covered += range(int(first, 16), int(last or first, 16) + 1)
    assert sorted(covered) == list(range(2048))


def test_private_records_are_named_and_never_shown() -> None:
    decoded = ee.decode(CHIP, RECIPE)
    private = [row for row in decoded["records"] if row["private"]]
    assert {row["records"] for row in private} == {"0xE0-0xE8", "0xF7", "0xFD", "0xFE", "0xFF"}
    assert all((row["raw"], row["value"], row["fields"]) == (None, None, []) for row in private)


def test_a_recipe_that_would_show_the_vin_is_refused() -> None:
    raw = load_yaml(RECIPE_PATH.read_text())
    for entry in raw["records"]:
        if entry["name"] == "VIN":
            entry |= {"private": False, "kind": "word"}
    with pytest.raises(ValidationError, match="must be marked private"):
        ee.EepromRecipe.model_validate(raw)


def test_a_recipe_that_gives_a_record_two_meanings_is_refused() -> None:
    raw = load_yaml(RECIPE_PATH.read_text())
    raw["records"].append({**raw["records"][0], "first": 0x79})
    with pytest.raises(ValidationError, match="listed twice: 0x79"):
        ee.EepromRecipe.model_validate(raw)


def test_a_comparison_lists_only_what_changed() -> None:
    assert ee.compare(CHIP, CHIP, RECIPE) == {"changed": [], "changed_count": 0, "same": True}
    after = set_records(CHIP, {0x57: 103, 0x54: 0x0030, 0x200: 5, 0xE0: 0x4142, 0xFE: 1})
    result = ee.compare(CHIP, after, RECIPE)
    changed = {row["records"]: row for row in result["changed"]}
    assert set(changed) == {"0x57", "0x53-0x54", "0x200", "0xE0-0xE8", "0xFE"}
    assert (changed["0x57"]["a"]["value"], changed["0x57"]["b"]["value"]) == (101, 103)
    km = [changed["0x53-0x54"][side]["value"] for side in "ab"]
    assert km[1] - km[0] == pytest.approx(0x20 / 2548, abs=1e-3)
    assert changed["0x200"]["a"]["raw"] == [0xFFFF]
    assert changed["0xE0-0xE8"]["b"] == {"raw": None, "value": None, "fields": []}


# --- the copies (A4) -----------------------------------------------------------------------


def test_nothing_but_the_download_tells_the_vin(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    copy_id = rig.run()["copy_id"]
    store = rig.job.store
    told = {
        "state": rig.job.state(),
        "copies": store.entries(),
        "decoded": ee.decode(store.data(copy_id), RECIPE),
        "events": rig.events,
        "sidecar": (store.root / f"{copy_id}.json").read_text(),
        "log": [(r.getMessage(), str(r.__dict__)) for r in caplog.records],
    }
    text = json.dumps(told, default=str)
    for secret in (VIN, VIN.encode().hex(), VIN[-6:], *map(str, (0xBEEF, 0xCAFE, 0xD1CE))):
        assert secret not in text
    assert VIN.encode() in store.data(copy_id)
    assert [(action, result) for action, result, _ in rig.events] == [("eeprom.read", "done")]


def test_a_copy_is_readable_by_its_owner_only(rig: Rig) -> None:
    copy_id = rig.run()["copy_id"]
    assert (rig.job.store.root / f"{copy_id}.bin").stat().st_mode & 0o077 == 0


def test_a_damaged_copy_is_not_served(rig: Rig) -> None:
    copy_id = rig.run()["copy_id"]
    path = rig.job.store.root / f"{copy_id}.bin"
    path.write_bytes(set_records(path.read_bytes(), {0: 1}))
    with pytest.raises(EepromCopyDamagedError):
        rig.job.store.data(copy_id)


@pytest.mark.parametrize("name", ["", "..", "../secrets", "20261229T000000Z", "a/b"])
def test_a_name_that_is_no_copy(tmp_path: Path, name: str) -> None:
    with pytest.raises(EepromCopyNotFoundError):
        EepromStore(tmp_path).data(name)


# --- over HTTP and MCP (A5) -----------------------------------------------------------------

AUTH = auth_headers()
OLD, NEW = "20261229T100000Z", "20261229T110000Z"


@dataclasses.dataclass
class Http:
    client: TestClient
    store: EepromStore


def _app(tmp_path: Path, **vehicle: str) -> tuple[FastAPI, EepromStore]:
    config = isolated_config(tmp_path, daemon={"afr_calibration": PROFILE / "afr_calibration.yaml"})
    config = config.model_copy(update={"vehicle": config.vehicle.model_copy(update=vehicle)})
    app = FastAPI()
    job = register_eeprom_routes(app, bare_context(config))
    assert job.store.root.is_relative_to(tmp_path)
    return app, job.store


@pytest.fixture
def http(tmp_path: Path) -> Iterator[Http]:
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        yield Http(client, store)


def keep_two(store: EepromStore) -> None:
    for copy_id, chip in ((OLD, CHIP), (NEW, set_records(CHIP, {0x58: 203}))):
        when = datetime.strptime(copy_id, "%Y%m%dT%H%M%S%z")
        store.add(chip, read_at=when, about={"calibration_id": "1TEST00000", "checks": []})


def test_every_route_needs_the_token(http: Http) -> None:
    paths = ("", "/compare?a=x&b=y", f"/{OLD}", f"/{OLD}/download")
    assert [http.client.get(f"/control/ecu/eeprom{p}").status_code for p in paths] == [401] * 4
    assert http.client.post("/control/ecu/eeprom/read").status_code == 401


def test_the_routes(http: Http) -> None:
    keep_two(http.store)

    def get(path: str) -> Any:
        response = http.client.get(f"/control/ecu/eeprom{path}", headers=AUTH)
        assert response.status_code == 200, response.text
        return response

    listed = get("").json()
    assert [copy["id"] for copy in listed["copies"]] == [NEW, OLD]
    assert listed["read"]["state"] == "idle"
    recipe_check = next(c for c in listed["read"]["preconditions"] if c["id"] == "recipe")
    assert recipe_check["ok"], recipe_check

    copy = get(f"/{OLD}").json()
    assert copy["copy"]["id"] == OLD
    assert rows(copy)["0x58"]["value"] == 202

    changed = get(f"/compare?a={OLD}&b={NEW}").json()
    assert (changed["a"]["id"], changed["b"]["id"]) == (OLD, NEW)
    assert [(c["records"], c["a"]["value"], c["b"]["value"]) for c in changed["changed"]] == [
        ("0x58", 202, 203)
    ]
    assert VIN not in json.dumps([listed, copy, changed])

    download = get(f"/{OLD}/download")
    assert download.content == CHIP
    assert f"ecm-eeprom-{OLD}.bin" in download.headers["content-disposition"]
    assert download.headers["cache-control"] == "no-store"


def test_a_copy_that_is_not_there_is_a_404(http: Http) -> None:
    for path in (f"/{OLD}", f"/{OLD}/download", f"/compare?a={OLD}&b={NEW}", "/..%2Fx"):
        assert http.client.get(f"/control/ecu/eeprom{path}", headers=AUTH).status_code == 404


def test_a_read_with_no_vehicle_is_a_409_with_the_reason(http: Http) -> None:
    response = http.client.post("/control/ecu/eeprom/read", headers=AUTH)
    assert response.status_code == 409
    assert "vehicle_state is" in response.json()["detail"]


def test_a_vehicle_without_a_recipe_is_told_so(tmp_path: Path) -> None:
    app, _store = _app(tmp_path, make="Tesla", model="Model T")
    with TestClient(app) as client:
        read = client.get("/control/ecu/eeprom", headers=AUTH).json()["read"]
    assert not read["can_start"]
    assert "CANary does not know how to read this vehicle's EEPROM" in read["blocked_by"]


async def test_the_mcp_tools_reach_these_routes(tmp_path: Path) -> None:
    client, audit = AsyncMock(), MCPAuditLogger(tmp_path / "audit.jsonl")
    await mcp_read.get_ecu_eeprom(client)
    await mcp_read.get_ecu_eeprom_copy(client, copy_id="../x")
    await mcp_read.compare_ecu_eeprom_copies(client, a=OLD, b=NEW)
    client.post_json.return_value = {"state": "running"}
    assert await mcp_write.read_ecu_eeprom(client, audit) == {"state": "running"}
    assert [(c.args[0], c.kwargs.get("params")) for c in client.get_json.await_args_list] == [
        ("/control/ecu/eeprom", None),
        ("/control/ecu/eeprom/..%2Fx", None),
        ("/control/ecu/eeprom/compare", {"a": OLD, "b": NEW}),
    ]
    assert client.post_json.await_args.args[0] == "/control/ecu/eeprom/read"
    assert "read_ecu_eeprom" in (tmp_path / "audit.jsonl").read_text()


# --- a real chip ----------------------------------------------------------------------------


@pytest.mark.skipif(not BENCH_COPY.exists(), reason="the bench ECM's EEPROM is not here")
def test_the_bench_ecms_chip_reads_as_described() -> None:
    chip = BENCH_COPY.read_bytes()
    # Booleans only, so a failure prints nothing of it.
    stored = ee.stored_vin(chip, RECIPE)
    assert stored is not None
    decoded = json.dumps(ee.decode(chip, RECIPE))
    leaked = stored in decoded
    assert not leaked
    assert ee.check_stored_twice(chip, RECIPE)["status"] == "pass"
    matches = ee.check_vin(chip, RECIPE, b"\x01" + stored.encode(), "")["status"] == "pass"
    assert matches
