"""The RAM-table job, its routes, and the K-line function it runs as (W11.C)."""

from __future__ import annotations

import asyncio
import functools
import json
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from src.analysis import ram_tables as rt
from src.collection import tuning_profile, tx_gate
from src.collection.kline.actions import KLINE_ACTIONS, KlineAction, KlineActions
from src.collection.kline.profile import KlineProfile
from src.collection.kline.sessions import MODULE_SESSIONS
from src.collection.kline.transport import KlineTransport, Mode
from src.collection.kline_collector import KlineCollector
from src.collection.reconnect import ReconnectPolicy
from src.config import KlineConfig
from src.control import ram_table_job as rj
from src.control.audit import ControlAuditLogger
from src.control.flashed_images import flashed_images
from src.control.ram_table_writer import KlineTableLink
from src.control.rom_library import RomLibrary, RomNotFoundError
from src.dashboard.api import create_app
from src.dashboard.routes import ram_tables as ram_table_routes
from src.decode.bindings import load_bindings
from src.features.live import LiveFeatureSource
from src.paths import DATA_DIR
from src.telemetry import TelemetryRecord
from src.vehicle.tune_revisions import TuneRevision, TuneRevisionRegistry
from tests.app import auth_headers
from tests.configs import daemon_test_config
from tests.ecu_flash_builders import signals
from tests.kline_builders import PINS, FakeLines, FakePort, World
from tests.ram_table_builders import PatchedEcm, edited, flashed, layout, link_to, spec
from tests.receiver_builders import Ecm, ReceiverBus, base_image, flashed_window, patched
from tests.rom_fixtures import synthetic_image, with_checksums
from tests.waits import HANG_GUARD_SECONDS, hang_guard_deadline

SLOT = 0xE0000
FUEL, TRIM_A = 0x220, 0x020
FLASHED = flashed()
KLINE_YAML = DATA_DIR / "platforms" / "nissan-xterra-n50" / "kline.yaml"


def image_with(table: bytes, **elsewhere: int) -> bytes:
    """A 1 MiB image running ``table`` from slot 1, checksummed."""
    image = bytearray(synthetic_image(checksums=False))
    image[SLOT : SLOT + len(table)] = table
    for offset, byte in elsewhere.items():
        image[int(offset.removeprefix("at_"), 16)] = byte
    return with_checksums(bytes(image))


FIRST = edited(FLASHED, {FUEL + 3: FLASHED[FUEL + 3] + 4, TRIM_A + 9: FLASHED[TRIM_A + 9] - 2})
SECOND = edited(FIRST, {FUEL + 3: FIRST[FUEL + 3] + 2})
FLASHED_IMAGE, FIRST_IMAGE, SECOND_IMAGE = (image_with(t) for t in (FLASHED, FIRST, SECOND))
#: Injector flow scaler, outside the map slots.
WITH_INJECTOR = image_with(FIRST, at_9254=0x11)
LIBRARY = {"1" * 64: FIRST_IMAGE, "2" * 64: SECOND_IMAGE, "3" * 64: WITH_INJECTOR}


class Rig:
    """The job over a fake ECM, with the K-line conversation run in place."""

    def __init__(self, tmp_path: Path) -> None:
        self.ecm = PatchedEcm(FLASHED)
        self.ecm.poke(SLOT, FLASHED)
        self.session = tmp_path / "sessions" / "2026-12-30T100000"
        self.recorded = [("ZS44A-flashed", FLASHED_IMAGE)]
        self.speed = 0.0
        #: How old the road speed is at each look; the last one stays.
        self.speed_ages = [0.1]
        self.events: list[tuple[str, str]] = []
        self.on_ecm: Callable[..., Any] = self.converse
        self.root = tmp_path
        self.job = self.new_job()

    def converse(self, _spec: rt.RamTables, _address: int, work: Callable[..., Any]) -> Any:
        return work(link_to(self.ecm)[0])

    def new_job(self) -> rj.RamTableJob:
        def read_signals() -> Any:
            reading = signals("engine_running", 650.0)
            age = self.speed_ages.pop(0) if len(self.speed_ages) > 1 else self.speed_ages[0]
            changed = {"vehicle_speed_kph": self.speed, "vehicle_speed_freshness_seconds": age}
            return type(reading)(**{**vars(reading), **changed})

        return rj.RamTableJob(
            vehicle=lambda: rj.over_kline(spec(), layout(), 0x10, lambda *a: self.on_ecm(*a)),
            image_for=LIBRARY.__getitem__,
            flashed_images=lambda: self.recorded,
            signals=read_signals,
            audit=ControlAuditLogger(self.root / "audit.jsonl"),
            ledger=self.root / rj.RAM_TABLES_LEDGER,
            session_dir=lambda: self.session,
            publish=lambda action, result, _payload: self.events.append((action, result)),
        )

    def read(self) -> dict[str, Any]:
        self.job.start_read()
        self.job.join(HANG_GUARD_SECONDS)
        return self.job.state()

    def send(self, sha: str | None) -> dict[str, Any]:
        self.job.start_apply(sha, self.job.preview(sha)["target_id"])
        self.job.join(HANG_GUARD_SECONDS)
        return self.job.state()


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def test_a_read_reports_what_runs_and_what_a_restart_loads(rig: Rig) -> None:
    rig.ecm.poke(rig.ecm.spec.window.address, FIRST)
    tables = rig.read()["tables"]
    assert (tables["live_id"], tables["flashed_id"]) == (rt.table_id(FIRST), rt.table_id(FLASHED))
    assert not tables["runs_flashed_table"]
    assert not tables["restart_reloads_flashed"]  # the marker is still there
    assert [(c["table"], c["flashed"], c["live"]) for c in tables["changes"]] == [
        ("timing_trim_a", FLASHED[TRIM_A + 9], FIRST[TRIM_A + 9]),
        ("fuel_targets", FLASHED[FUEL + 3], FIRST[FUEL + 3]),
    ]
    assert all(c["flashed_value"] != c["live_value"] for c in tables["changes"])
    assert rig.ecm.written == []


def test_a_restart_forgets_that_the_receiver_was_another_version(rig: Rig) -> None:
    """The ECM may have been flashed: the factory ROM was reported to have one (2026-12-29)."""
    answers = rig.on_ecm

    def another_version(*_args: Any) -> Any:
        raise rt.RamTableRefusalError("other_receiver", "version 1")

    rig.on_ecm = another_version
    assert rig.read()["other_receiver"]
    rig.job.ecm_stopped("2026-12-30T06:26:46+00:00")
    assert not rig.job.state()["other_receiver"]
    rig.on_ecm = answers
    assert not rig.read()["other_receiver"]


def test_a_change_right_after_a_read_waits_for_polling(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read stopped polling, so the road speed is old: refused on the bench (2026-12-29)."""
    rig.read()
    rig.speed_ages = [5.0, 5.0, 0.1]
    assert rig.send("1" * 64)["last"]["outcome"] == "applied"
    monkeypatch.setattr(rj, "SPEED_WAIT_S", 0.1)
    rig.speed_ages = [5.0]
    with pytest.raises(rt.RamTableRefusalError, match="no fresh road speed"):
        rig.send(None)


def test_the_loop_send_drive_send_again_go_back(rig: Rig) -> None:
    rig.read()
    first = rig.send("1" * 64)
    assert (first["last"]["outcome"], first["running"]) == ("applied", None)
    assert rig.ecm.table == FIRST
    assert first["tables"]["image_sha256"] == "1" * 64
    # The next change is planned from the table the ECM was read back to hold.
    assert rig.job.preview("2" * 64)["cells"] == 1
    assert rig.send("2" * 64)["last"]["table_id"] == rt.table_id(SECOND)
    assert rig.job.preview(None)["restores_flashed"]
    assert rig.send(None)["tables"]["runs_flashed_table"]
    assert rig.ecm.table == FLASHED
    assert [event for event in rig.events if event[0] == "ram_tables.apply"] == [
        ("ram_tables.apply", "applied")
    ] * 3


def test_every_result_is_in_the_session_with_the_whole_table(rig: Rig) -> None:
    rig.read()
    rig.send("1" * 64)
    lines = (rig.session / rj.RAM_TABLES_LEDGER).read_text().splitlines()
    rows = [json.loads(line) for line in lines]
    assert [(row["event"], row["table_id"]) for row in rows] == [
        ("read", rt.table_id(FLASHED)),
        ("applied", rt.table_id(FIRST)),
    ]
    assert bytes.fromhex(rows[1]["table_hex"]) == FIRST
    assert rows[1]["image_sha256"] == "1" * 64
    assert (rig.root / rj.RAM_TABLES_LEDGER).read_text().splitlines() == lines


def test_after_a_daemon_restart_a_read_still_names_the_image(rig: Rig) -> None:
    rig.read()
    rig.send("1" * 64)
    rig.job = rig.new_job()
    assert rig.job.state()["tables"] is None
    assert rig.read()["tables"]["image_sha256"] == "1" * 64


def test_an_ecm_restart_is_noticed_and_nothing_is_sent(rig: Rig) -> None:
    rig.read()
    rig.send("1" * 64)
    rig.ecm.restart(FLASHED)
    before = len(rig.ecm.written)
    state = rig.send("2" * 64)
    assert (state["last"]["outcome"], state["last"]["reason"]) == ("refused", "table_moved")
    assert len(rig.ecm.written) == before
    assert state["tables"] is None  # what was read no longer stands
    assert rig.read()["tables"]["runs_flashed_table"]


def test_an_image_that_needs_a_flash_is_refused_by_name(rig: Rig) -> None:
    rig.read()
    with pytest.raises(rt.RamTableRefusalError, match="also changes what RAM cannot carry"):
        rig.job.preview("3" * 64)


def test_an_unknown_flashed_image_is_a_warning_not_a_pass(rig: Rig) -> None:
    rig.read()
    assert rig.job.preview("1" * 64)["warnings"] == []
    rig.recorded = []
    (missing,) = rig.job.preview("3" * 64)["warnings"]
    assert "No recorded flash" in missing
    rig.recorded = [("ZS44A-other", SECOND_IMAGE)]
    (differs,) = rig.job.preview("3" * 64)["warnings"]
    assert "ZS44A-other" in differs


def test_an_older_record_is_used_when_the_ecm_agrees_with_it(rig: Rig) -> None:
    """Flashed back to an earlier image by something that records nothing."""
    rig.read()
    rig.recorded.insert(0, ("ZS44A-other", SECOND_IMAGE))
    assert rig.job.preview("1" * 64)["warnings"] == []
    with pytest.raises(rt.RamTableRefusalError, match="also changes what RAM cannot carry"):
        rig.job.preview("3" * 64)


def test_canarys_own_flash_is_a_recorded_one(tmp_path: Path) -> None:
    """The bench ECM ran an image CANary had flashed and had in its library, and the
    preview said it was not there: only the hand-kept history was read (2026-12-29). An
    image read out of the ECM says what it held just as well."""

    def attempt(day: int, sha256: str, **fields: Any) -> None:
        at = f"2026-12-{day}T01:13:12+00:00"
        record = {"ok": True, "rehearsal": False, "image_sha256": sha256, "finished_at": at}
        (tmp_path / f"flash-202612{day}T011225Z.json").write_text(json.dumps(record | fields))

    attempt(10, "1" * 64)
    attempt(20, "2" * 64)
    attempt(21, "3" * 64, rehearsal=True)
    attempt(22, "3" * 64, ok=False)
    attempt(23, "9" * 64)  # no longer in the library
    (tmp_path / "flash-20261224T000000Z.json").write_text("{")

    class Library:
        def __init__(self, *revisions: TuneRevision) -> None:
            self.revisions = revisions
            self.reads: list[tuple[str, str]] = []

        def ecu_reads(self) -> list[tuple[str, str]]:
            return self.reads

        def registry(self) -> TuneRevisionRegistry | None:
            return TuneRevisionRegistry(revisions=list(self.revisions)) if self.revisions else None

        def image(self, sha256: str) -> bytes:
            if sha256 not in LIBRARY:
                raise RomNotFoundError(sha256)
            return LIBRARY[sha256]

    def names(library: Library) -> list[str]:
        found = flashed_images(cast(RomLibrary, library), tmp_path)
        return [name.split()[0] for name, _ in found]

    assert names(Library()) == ["2" * 12, "1" * 12]
    by_hand = TuneRevision(
        revision="ZS44A-by-hand",
        flashed_at=datetime(2026, 12, 15, tzinfo=UTC),
        image_sha256="3" * 64,
    )
    library = Library(by_hand)
    assert names(library) == ["2" * 12, "ZS44A-by-hand", "1" * 12]
    library.reads = [("2026-12-25T10:00:00+00:00", "3" * 64)]
    assert names(library) == ["3" * 12, "2" * 12, "ZS44A-by-hand", "1" * 12]


def test_a_change_needs_a_read_and_the_previewed_id(rig: Rig) -> None:
    with pytest.raises(rt.RamTableRefusalError, match="not_read"):
        rig.job.preview("1" * 64)
    rig.read()
    with pytest.raises(rt.RamTableRefusalError, match="not_the_previewed_change"):
        rig.job.start_apply("1" * 64, rt.table_id(SECOND))
    rig.speed = 12.0
    with pytest.raises(rt.RamTableRefusalError, match="moving"):
        rig.job.start_apply("1" * 64, rt.table_id(FIRST))
    assert rig.ecm.written == []


def test_a_line_that_was_busy_leaves_the_read_standing(rig: Rig) -> None:
    rig.read()

    def busy(*_args: Any) -> None:
        raise rt.RamTableRefusalError("line_unavailable", "a scan tool has the line")

    rig.on_ecm = busy
    state = rig.send("1" * 64)
    assert state["last"]["detail"] == "a scan tool has the line"
    assert state["tables"]["live_id"] == rt.table_id(FLASHED)


def test_an_unknown_outcome_forgets_what_the_ecm_holds(rig: Rig) -> None:
    rig.read()
    rig.ecm.dies_after = 2
    state = rig.send("1" * 64)
    assert state["last"]["outcome"] == "unknown"
    assert "Do not drive" in state["last"]["detail"]
    assert state["tables"] is None


def test_one_operation_at_a_time(rig: Rig) -> None:
    rig.read()
    inside: list[str] = []

    def nested(_spec: Any, _address: int, work: Callable[..., Any]) -> Any:
        with pytest.raises(rt.RamTableRefusalError, match="busy"):
            rig.job.start_read()
        inside.append("ran")
        return rig.converse(_spec, _address, work)

    rig.on_ecm = nested
    assert rig.send("1" * 64)["last"]["outcome"] == "applied"
    assert inside == ["ran"]


# -- through the collector ---------------------------------------------------


@pytest.fixture
def clean_line() -> Iterator[None]:
    def clean() -> None:
        tx_gate.reset_ecm_session_claims()
        tx_gate.set_passive(False, source="test")
        KLINE_ACTIONS.reset()

    clean()
    yield
    clean()


def _collector(ecm: PatchedEcm, actions: KlineActions, world: World) -> KlineCollector:
    def factory(profile: KlineProfile, mode: Mode) -> KlineTransport:
        return KlineTransport(
            profile,
            mode=mode,
            pins=PINS,
            open_port=lambda: FakePort(world, ecm),
            open_lines=lambda: FakeLines(world),
            clock=world.clock,
            sleep=world.sleep,
            mark_port=lambda _: True,
        )

    fast = ReconnectPolicy(initial_delay_seconds=0.01, max_delay_seconds=0.01)
    return KlineCollector(
        KlineConfig(enabled=True, poll_interval_seconds=0.01, sniff=False),
        KLINE_YAML,
        DATA_DIR / "dids.yaml",
        entries=lambda: (),
        transport_factory=factory,
        reconnect_policy=fast,
        actions=actions,
    )


async def test_the_collector_hosts_the_conversation_and_gives_the_line_back(
    clean_line: None,
) -> None:
    ecm, actions, world = PatchedEcm(FLASHED), KlineActions(), World()
    make_link = functools.partial(KlineTableLink, sleep=world.sleep, clock=world.clock)
    on_ecm = functools.partial(rj.run_on_ecm, spec(), 0x10, actions=actions, make_link=make_link)
    owners: list[str] = []

    def work(link: Any) -> bytes:
        owners.append(tx_gate.ecm_session_owner())
        table: bytes = link.read_table()
        return table

    queue: asyncio.Queue[TelemetryRecord] = asyncio.Queue()
    stop = asyncio.Event()
    running = asyncio.create_task(_collector(ecm, actions, world).run(queue, stop))
    try:
        while not actions.available:
            await asyncio.sleep(0.01)
        table = await asyncio.to_thread(on_ecm, work)
        with pytest.raises(rt.RamTableRefusalError, match="not_this_patch"):
            await asyncio.to_thread(on_ecm, _refuse)
        # A conversation that raised did not take the collector down with it.
        again = await asyncio.to_thread(on_ecm, work)
    finally:
        stop.set()
        await asyncio.wait_for(running, HANG_GUARD_SECONDS)
    assert table == again == FLASHED
    assert owners == ["kline", "kline"]  # CAN polling stood aside
    assert tx_gate.ecm_session_owner() == "can_diagnostics"
    assert MODULE_SESSIONS.owner(0x10) == "none"


def _refuse(_link: Any) -> None:
    raise rt.RamTableRefusalError("not_this_patch", "another program")


def test_without_a_collector_nothing_is_sent() -> None:
    with pytest.raises(rt.RamTableRefusalError, match="line_unavailable"):
        rj.run_on_ecm(spec(), 0x10, lambda link: link.read_table(), actions=KlineActions())


def test_a_request_the_collector_never_takes_is_withdrawn() -> None:
    actions = KlineActions()
    actions.attach()
    with pytest.raises(rt.RamTableRefusalError, match="nothing sent"):
        rj.run_on_ecm(
            spec(), 0x10, lambda link: link.read_table(), actions=actions, pickup_timeout=0.01
        )
    assert not actions.pending()


def test_only_a_ram_tables_function_carries_a_conversation() -> None:
    with pytest.raises(ValueError, match="carries its conversation"):
        KlineAction(kind="ram_tables", module="ECM", address=0x10)
    with pytest.raises(ValueError, match="carries its conversation"):
        KlineAction(
            kind="clear_codes", module="SRS", address=0x58, request=b"\x14", run=lambda _t: ""
        )


# -- over HTTP ---------------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    config = daemon_test_config(tmp_path)
    # The truck's own profile, as a scoped daemon has it.
    config.daemon.afr_calibration = DATA_DIR / "nissan-xterra-2008" / "afr_calibration.yaml"
    config.daemon.kline_profile = KLINE_YAML
    config.vehicle.make, config.vehicle.model, config.vehicle.year = "Nissan", "Xterra", 2008
    config.collection.storage_path.mkdir(parents=True, exist_ok=True)
    app = create_app(
        config,
        anomalies_dir=tmp_path / "anomalies",
        control_token=auth_headers()["Authorization"].removeprefix("Bearer "),
        audit_logger=ControlAuditLogger(tmp_path / "audit.jsonl"),
    )
    return TestClient(app)


def test_the_routes_need_the_token(client: TestClient) -> None:
    assert client.get("/control/ecu/ram-tables").status_code in (401, 403)
    assert client.post("/control/ecu/ram-tables/read").status_code in (401, 403)


def test_state_before_any_read(client: TestClient) -> None:
    reply = client.get("/control/ecu/ram-tables", headers=auth_headers())
    assert reply.status_code == 200
    assert reply.json() == {
        "running": None,
        "tables": None,
        "last": None,
        "canary_rom": None,
        "other_receiver": False,
        "reload": None,
    }


def test_the_restart_watch_runs_with_the_app_and_can_be_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_line: None
) -> None:
    """The whole of it wired as the daemon wires it: the vehicle's own frames in, and the
    ECM asked over the bus the daemon opens."""
    image = patched(base_image())
    bus = ReceiverBus(Ecm(image))
    monkeypatch.setattr(ram_table_routes, "bus_factory", lambda _config: bus)
    known = {**tuning_profile.calibration_snapshot(), "ecu_calibration_id": "1ZS44ACAN01"}
    monkeypatch.setattr(tuning_profile, "calibration_snapshot", lambda: known)
    config = daemon_test_config(tmp_path)
    config.daemon.afr_calibration = DATA_DIR / "nissan-xterra-2008" / "afr_calibration.yaml"
    config.vehicle.make, config.vehicle.model, config.vehicle.year = "Nissan", "Xterra", 2008
    config.collection.storage_path.mkdir(parents=True, exist_ok=True)
    live = LiveFeatureSource(config=config, bindings=load_bindings(DATA_DIR / "bindings.yaml"))
    app = create_app(
        config,
        anomalies_dir=tmp_path / "anomalies",
        control_token=auth_headers()["Authorization"].removeprefix("Bearer "),
        audit_logger=ControlAuditLogger(tmp_path / "audit.jsonl"),
        live_source=live,
    )
    path, deadline = "/control/ecu/ram-tables", hang_guard_deadline()
    with TestClient(app) as client:
        assert client.get(path, headers=auth_headers()).json()["reload"]["status"] == (
            "nothing_approved"
        )

        def read_unasked() -> bool:
            live.observe(TelemetryRecord(datetime.now(UTC), "can", "0x1F9", "00" * 8))
            tables = client.get(path, headers=auth_headers()).json()["tables"]
            return tables is not None and tables["runs_flashed_table"]

        while not read_unasked():
            assert time.monotonic() < deadline
            time.sleep(0.05)
        # A screen that is not paired is told too.
        for view in ("compact", "full"):
            told = client.get(f"/status?view={view}").json()["ram_tables"]
            assert (told["status"], told["news"]) == ("nothing_approved", None)
        assert client.post(f"{path}/stop-reloading").status_code in (401, 403)
        stopped = client.post(f"{path}/stop-reloading", headers=auth_headers())
        assert (stopped.status_code, stopped.json()["reload"]["approved_table_id"]) == (200, None)
    assert not any(t.name == "ram-table-keeper" for t in threading.enumerate())


def test_going_back_to_the_flashed_table_must_be_asked_for(client: TestClient) -> None:
    path = "/control/ecu/ram-tables"
    for body in ({}, {"image_sha256": None}, {"confirm_target_id": "ram-1"}):
        assert client.post(path, headers=auth_headers(), json=body).status_code == 422, body
    asked = {"image_sha256": None, "confirm_target_id": "ram-1"}
    reply = client.post(path, headers=auth_headers(), json=asked)
    assert reply.status_code == 409
    assert "not_read" in reply.json()["detail"]


@pytest.mark.parametrize(
    ("calibration", "why"),
    [(None, "no_calibration"), ("1ZZ99Z00000", "no_rom_map")],
)
def test_a_read_is_refused_unless_this_ecm_is_known_to_run_from_ram(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, calibration: str | None, why: str
) -> None:
    monkeypatch.setattr(
        tuning_profile, "calibration_snapshot", lambda: {"ecu_calibration_id": calibration}
    )
    reply = client.post("/control/ecu/ram-tables/read", headers=auth_headers())
    assert (reply.status_code, why in reply.json()["detail"]) == (409, True), reply.json()


def test_canarys_own_rom_is_read_and_changed_over_can(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, clean_line: None
) -> None:
    """The same routes, by the id the ECM reports: no K-line, and the compiled receiver
    answering on the bus the daemon opens."""
    image = patched(base_image())
    bus = ReceiverBus(Ecm(image))
    monkeypatch.setattr(ram_table_routes, "bus_factory", lambda _config: bus)
    monkeypatch.setattr(
        tuning_profile, "calibration_snapshot", lambda: {"ecu_calibration_id": "1ZS44ACAN01"}
    )
    reply = client.post("/control/ecu/ram-tables/read", headers=auth_headers())
    assert reply.status_code == 202, reply.json()
    client.app.state.ram_table_job.join(HANG_GUARD_SECONDS)  # type: ignore[attr-defined]
    state = client.get("/control/ecu/ram-tables", headers=auth_headers()).json()
    assert state["last"]["outcome"] == "read", state["last"]
    assert state["tables"]["live_id"] == rt.table_id(flashed_window(image))
    assert state["tables"]["runs_flashed_table"]
    assert (state["canary_rom"], state["tables"]["flashed_image_sha256"]) == (True, None)
    # Nothing here shows the vehicle is parked, so a change goes no further than asking.
    asked = {"image_sha256": None, "confirm_target_id": "ram-1"}
    refused = client.post("/control/ecu/ram-tables", headers=auth_headers(), json=asked)
    assert (refused.status_code, "nothing_to_change" in refused.json()["detail"]) == (409, True)
    assert tx_gate.ecm_session_owner() == "can_diagnostics"


def test_a_read_on_the_trucks_calibration_gets_as_far_as_the_line(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The vehicle's own files resolve; this install just has no K-line collector."""
    monkeypatch.setattr(
        tuning_profile, "calibration_snapshot", lambda: {"ecu_calibration_id": "1ZS44A00000"}
    )
    reply = client.post("/control/ecu/ram-tables/read", headers=auth_headers())
    assert reply.status_code == 202, reply.json()
    client.app.state.ram_table_job.join(HANG_GUARD_SECONDS)  # type: ignore[attr-defined]
    state = client.get("/control/ecu/ram-tables", headers=auth_headers()).json()
    last = state["last"]
    assert state["canary_rom"] is False
    assert (last["outcome"], last["reason"]) == ("refused", "line_unavailable")
    assert "collector is not running" in last["detail"]
