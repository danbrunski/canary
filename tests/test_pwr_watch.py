"""The Pi's half of CANary-PWR: the root watcher, the shutdown hook, the recorder.

``scripts/pwr_supervisor.py`` reads the board and powers the Pi off;
``systemd/canary-pwr-shutdown.py`` tells the board when that is done;
``src/collection/pwr_board_collector.py`` records what the watcher publishes.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import struct
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from scripts import pwr_supervisor as pwr
from src.collection.collectors import _pwr_board_collectors
from src.collection.pwr_board_collector import PwrRecords, collect_pwr_board
from src.config import CanaryConfig
from src.config.auxiliary import NonvolatileWriteConfig
from src.paths import REPO_ROOT
from src.telemetry import TelemetryRecord
from src.yaml_load import load_yaml
from tests.configs import EXAMPLE_YAML

TOOL = pwr.load_tool()
REGMAP = TOOL.load_register_map()
CONSTS = REGMAP.consts


def registers(**values: Any) -> dict[str, Any]:
    """A running 0.2 board on a healthy 12.6 V, with ``values`` on top."""
    raw = bytearray(REGMAP.size)
    base: dict[str, Any] = {
        "magic": b"CPWR",
        "fw_minor": 2,
        "devices": 0b11,
        "ina_bus": 4056,
        "ina_shunt": 1318,
        "ina_samples": 10,
        "vrefint_cal": 1655,
        "adc_vrefint": 1505,
        "adc_vin": 2040,
        "state": CONSTS["PWR_STATE_RUN"],
        "wake": CONSTS["PWR_WAKE_CAN"],
        "vin_parked_min": 0xFFFF,
        "history_s": 900,
        **values,
    }
    for field in REGMAP.fields:
        count = len(struct.unpack_from("<" + field.fmt, raw, field.offset))
        value = base.get(field.name, [0] * count if count > 1 else 0)
        if isinstance(value, list):
            struct.pack_into(
                "<" + field.fmt, raw, field.offset, *value, *[0] * (count - len(value))
            )
        else:
            struct.pack_into("<" + field.fmt, raw, field.offset, value)
    decoded: dict[str, Any] = REGMAP.decode(bytes(raw))
    return decoded


def flag(name: str) -> int:
    return 1 << int(CONSTS[f"PWR_FLAG_{name}"])


def block(**values: Any) -> dict[str, Any]:
    return pwr.pwr_block(TOOL.summarize(registers(**values), REGMAP))


def battery(volts: float) -> dict[str, Any]:
    """A board that has flagged the battery, which now reads ``volts``."""
    at_2040 = block(adc_vin=2040)["battery_volts"]
    return registers(flags=flag("BATTERY_LOW"), adc_vin=round(2040 * volts / at_2040))


class FakeBoard:
    regmap = REGMAP

    def __init__(self) -> None:
        self.values: dict[str, Any] | None = registers()
        self.written: list[bytes] = []

    def app_registers(self) -> dict[str, Any] | None:
        return self.values

    def app_write(self, data: bytes) -> bool:
        self.written.append(data)
        return True


class Pi:
    """Runs the watcher's loop on a fake clock; ``script`` changes the world."""

    def __init__(self, tmp_path: Path) -> None:
        self.t = 1000.0
        self.board = FakeBoard()
        self.line = 1
        self.hold = 0.0
        self.off_at: float | None = None
        self.records: list[dict[str, Any]] = []
        self.request = tmp_path / "poweroff_request"

    def run(
        self, seconds: float, script: Callable[[float], None] = lambda t: None, **options: Any
    ) -> None:
        start, end = self.t, self.t + seconds

        def sleep(dt: float) -> None:
            self.t += dt
            script(self.t - start)

        def poweroff() -> None:
            self.off_at = self.t - start

        pwr.run(
            self.board,
            read_line=lambda: self.line,
            read_hold=lambda: self.hold,
            write_status=self.records.append,
            poweroff=poweroff,
            stopping=lambda: self.t >= end,
            request_file=self.request,
            clock=lambda: self.t,
            wall=lambda: self.t,
            sleep=sleep,
            **options,
        )


@pytest.fixture
def pi(tmp_path: Path) -> Pi:
    return Pi(tmp_path)


# ---- decoding ------------------------------------------------------------------


def test_the_supervisor_block_decodes() -> None:
    sup = block(
        flags=flag("BATTERY_LOW"),
        crank_count=5,
        crank_age_s=12,
        cranks=[12500, 7400, 1400, 300, 12400, 7000, 1500, 0xFFFF],
        history_count=2,
        history=[12600, 12550],
        vin_parked_min=12500,
    )["supervisor"]
    assert (sup["state"], sup["wake"], sup["off_cause"]) == ("run", "can", "none")
    assert sup["flags"]["battery_low"] and not sup["flags"]["input_gone"]
    # The fifth crank wrapped into slot 0, so it is the newest; slot 1 is the second.
    assert sup["cranks"][0] == {
        "rest_volts": 12.5,
        "min_volts": 7.4,
        "seconds": 1.4,
        "recovery_s": 0.3,
    }
    assert len(sup["cranks"]) == 4 and sup["cranks"][3]["recovery_s"] is None
    assert sup["parked_history_volts"] == [12.6, 12.55]
    assert sup["parked_min_volts"] == 12.5


def test_firmware_without_a_supervisor_is_not_read_as_one() -> None:
    """0.1 answers 0xFF from 0x80 on: every flag set, state 0xFF."""
    old = block(fw_minor=1, flags=0xFF, state=0xFF)
    assert old["supervisor"] is None and not old["can_wake_pi"]
    assert not old["battery_low"] and not old["input_gone"]


def test_the_tool_prints_both_kinds() -> None:
    text = TOOL.render(TOOL.summarize(registers(crank_count=1, cranks=[12500, 7400, 900]), REGMAP))
    assert "supervisor: run" in text and "crank: 12.50 -> 7.40 V" in text
    old = TOOL.render(TOOL.summarize(registers(fw_minor=1), REGMAP))
    assert "switches nothing" in old


# ---- powering off --------------------------------------------------------------


def test_nothing_happens_on_a_healthy_supply(pi: Pi) -> None:
    pi.run(3600)
    assert pi.off_at is None
    assert pi.records[-1]["shutdown_state"] == "input_present"
    assert pi.records[-1]["input_lost"] is False
    assert 3500 <= len(pi.records) <= 3700, "one heartbeat a second"


def test_a_power_failure_powers_off_within_a_second_even_under_a_hold(pi: Pi) -> None:
    pi.hold = 3600.0

    def unplug(t: float) -> None:
        if t >= 10:
            pi.line = 0

    pi.run(60, unplug)
    assert pi.off_at is not None and 10 <= pi.off_at < 11
    assert pi.records[-1]["countdown_reason"] == "power_fail"
    assert pi.records[-1]["input_lost"] is True


def test_a_single_low_sample_is_a_glitch(pi: Pi) -> None:
    def glitch(t: float) -> None:
        pi.line = 0 if 10 <= t < 10.15 else 1

    pi.run(60, glitch)
    assert pi.off_at is None


def test_a_board_that_does_not_answer_is_still_obeyed(pi: Pi) -> None:
    pi.board.values = None
    pi.line = 0
    pi.run(10)
    assert pi.off_at is not None


def test_usb_c_holds_the_pi_up_through_an_unplug(pi: Pi) -> None:
    """No current from the board: the Pi has a supply of its own. That must
    still hold when the board's bank runs out and it stops answering."""

    def bench(t: float) -> None:
        if t >= 5:
            pi.line = 0
            pi.board.values = registers(ina_shunt=10) if t < 60 else None

    pi.run(600, bench)
    assert pi.off_at is None
    assert pi.records[-1]["shutdown_state"] == "held_external_power"


def test_a_dead_current_sensor_is_not_a_usb_c_supply(pi: Pi) -> None:
    pi.board.values = registers(devices=0b10, ina_shunt=0)
    pi.line = 0
    pi.run(10)
    assert pi.off_at is not None


def test_a_low_battery_powers_off_after_the_grace_unless_held(pi: Pi) -> None:
    pi.board.values = battery(11.2)
    pi.hold = 1.0
    pi.run(900)
    assert pi.off_at is None
    assert pi.records[-1]["shutdown_state"] == "held_keepalive"
    pi.hold = 0.0
    pi.run(900)
    assert pi.off_at == pytest.approx(300, abs=2)


def test_a_missed_read_does_not_restart_the_low_battery_countdown(pi: Pi) -> None:
    low = battery(11.2)

    def flaky(t: float) -> None:
        pi.board.values = None if int(t) % 7 == 0 else low

    pi.run(900, flaky)
    assert pi.off_at == pytest.approx(300, abs=10)


def test_the_boards_flag_alone_does_not_power_the_pi_off(pi: Pi) -> None:
    """Key on, engine off: 2026-12-29, 11.7 V, and the Pi went in the driveway."""
    pi.board.values = battery(11.7)
    pi.run(3600)
    assert pi.off_at is None
    assert pi.records[-1]["pwr"]["battery_low"]
    assert pi.records[-1]["shutdown_state"] == "input_present"
    assert pi.records[-1]["countdown_reason"] is None


def test_a_reading_that_wobbles_across_the_limit_still_counts(pi: Pi) -> None:
    def wobble(t: float) -> None:
        pi.board.values = battery(11.5 if int(t) % 5 == 0 else 11.35)

    pi.board.values = battery(11.35)
    pi.run(900, wobble)
    assert pi.off_at == pytest.approx(300, abs=2)


def test_a_battery_that_comes_back_stops_the_countdown(pi: Pi) -> None:
    def recover(t: float) -> None:
        pi.board.values = battery(11.2 if t < 200 else 11.7)

    pi.board.values = battery(11.2)
    pi.run(900, recover)
    assert pi.off_at is None and pi.records[-1]["seconds_lost"] == 0.0


def test_the_limit_is_a_setting(pi: Pi) -> None:
    pi.board.values = battery(11.6)
    pi.run(900, low_battery_volts=11.65)
    assert pi.off_at == pytest.approx(300, abs=2)


def test_a_flag_with_no_voltage_reading_is_obeyed() -> None:
    watch = pwr.PowerWatch(low_battery_grace_s=300.0)
    board = {**block(flags=flag("BATTERY_LOW")), "battery_volts": None}

    def look(now: float) -> str | None:
        return watch.update(line_low=False, board=board, keepalive_s=0.0, requested=False, now=now)

    assert look(0.0) is None and look(299.0) is None
    assert look(301.0) == "the vehicle battery is low"


def test_the_pi_outlasts_the_voltage_an_ecu_flash_may_run_at() -> None:
    """The Pi must not power itself off in the middle of a flash it allowed."""
    unit = (REPO_ROOT / "systemd/ups-shutdown.service").read_text()
    shipped = re.findall(r"^Environment=PWR_LOW_BATTERY_VOLTS=([\d.]+)$", unit, re.MULTILINE)
    assert [float(volts) for volts in shipped] == [pwr.LOW_BATTERY_VOLTS]
    example = load_yaml(EXAMPLE_YAML.read_text())["nonvolatile_write"]["min_battery_voltage"]
    floors = (NonvolatileWriteConfig().min_battery_voltage, float(example))
    assert all(pwr.LOW_BATTERY_VOLTS < floor for floor in floors)


def test_the_daemons_request_is_carried_out_once(pi: Pi) -> None:
    def ask(t: float) -> None:
        if 5 <= t < 5.1:
            pi.request.write_text("idle\n")
            os.utime(pi.request, (pi.t, pi.t))

    pi.run(60, ask)
    assert pi.off_at is not None and pi.off_at < 6
    assert not pi.request.exists()


def test_a_request_left_over_from_before_is_dropped(pi: Pi) -> None:
    pi.request.write_text("idle\n")
    os.utime(pi.request, (pi.t, pi.t))
    pi.run(60)
    assert pi.off_at is None and not pi.request.exists()


# ---- heartbeats ------------------------------------------------------------------


def _beats(board: FakeBoard) -> list[int]:
    head = bytes([CONSTS["PWR_REG_COMMAND"], CONSTS["PWR_CMD_HEARTBEAT"]])
    assert all(data[:2] == head and len(data) == 4 for data in board.written)
    return [data[2] | data[3] << 8 for data in board.written]


def test_heartbeats_are_off_unless_asked_for(pi: Pi) -> None:
    pi.run(600)
    assert pi.board.written == []


def test_heartbeats_come_four_to_a_timeout_and_stop_with_a_disarm(pi: Pi) -> None:
    pi.run(600, watchdog_s=120)
    beats = _beats(pi.board)
    assert beats[-1] == 0, "a stopped watcher is not a hung Pi"
    assert set(beats[:-1]) == {120} and 18 <= len(beats) <= 22


def test_old_firmware_gets_no_heartbeats(pi: Pi) -> None:
    pi.board.values = registers(fw_minor=1)
    pi.run(600, watchdog_s=120)
    assert pi.board.written == []


# ---- the shutdown hook --------------------------------------------------------------


@pytest.fixture
def hook() -> ModuleType:
    path = REPO_ROOT / "systemd" / "canary-pwr-shutdown.py"
    spec = importlib.util.spec_from_file_location("canary_pwr_shutdown", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_hook(
    hook: ModuleType, monkeypatch: pytest.MonkeyPatch, head: bytes, verb: str
) -> list[bytes]:
    written: list[bytes] = []
    monkeypatch.setattr(hook.os, "open", lambda *_a: 99)
    monkeypatch.setattr(hook.os, "close", lambda _fd: None)
    monkeypatch.setattr(hook.os, "read", lambda _fd, n: head[:n])
    monkeypatch.setattr(hook.os, "write", lambda _fd, data: written.append(bytes(data)))
    monkeypatch.setattr(hook.fcntl, "ioctl", lambda *_a: 0)
    assert hook.main(["canary-pwr", verb]) == 0
    monkeypatch.undo()
    return [data for data in written if len(data) > 1]


@pytest.mark.parametrize(
    ("verb", "kind"),
    [("poweroff", "OFF"), ("halt", "OFF"), ("reboot", "REBOOT"), ("kexec", "REBOOT")],
)
def test_the_hook_speaks_the_firmwares_command(
    hook: ModuleType, monkeypatch: pytest.MonkeyPatch, verb: str, kind: str
) -> None:
    expected = (
        bytes(
            [
                CONSTS["PWR_REG_COMMAND"],
                CONSTS["PWR_CMD_GOING_DOWN"],
                CONSTS[f"PWR_DOWN_{kind}"],
            ]
        )
        + CONSTS["PWR_CMD_GOING_DOWN_KEY"].encode()
    )
    assert _run_hook(hook, monkeypatch, b"CPWR\x00\x02", verb) == [expected]
    assert hook.ADDR == CONSTS["PWR_I2C_ADDR"]
    assert hook.MIN_FIRMWARE == TOOL.SUPERVISOR_SINCE


@pytest.mark.parametrize("head", [b"CPWR\x00\x01", b"\xff" * 6, b"", b"CPWR"])
def test_the_hook_says_nothing_to_anything_else(
    hook: ModuleType, monkeypatch: pytest.MonkeyPatch, head: bytes
) -> None:
    assert _run_hook(hook, monkeypatch, head, "poweroff") == []


def test_the_hook_never_fails_a_shutdown(hook: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_bus(*_a: Any) -> int:
        raise OSError("no such device")

    monkeypatch.setattr(hook.os, "open", no_bus)
    assert hook.main(["canary-pwr", "poweroff"]) == 0
    assert hook.main(["canary-pwr"]) == 0


# ---- recording -----------------------------------------------------------------------


def _heartbeat(ts: float, **values: Any) -> dict[str, Any]:
    return {"ts": ts, "pwr": block(**values)}


def test_each_heartbeat_is_recorded_once_and_a_stale_one_never() -> None:
    records = PwrRecords()
    first = {r.channel: r for r in records.take(_heartbeat(100.0), now=100.5)}
    assert set(first) == {
        "PWR_BATTERY_VOLTAGE",
        "PWR_PI_VOLTAGE",
        "PWR_PI_CURRENT",
        "PWR_BANK_VOLTAGE",
    }
    assert first["PWR_BATTERY_VOLTAGE"].value == pytest.approx(12.6, abs=0.1)
    assert first["PWR_PI_CURRENT"].value == pytest.approx(0.659)
    assert records.take(_heartbeat(100.0), now=101.0) == []
    assert records.take(_heartbeat(101.0), now=150.0) == []
    assert records.take({"ts": 200.0, "soc": 90}, now=200.0) == []
    assert records.take(None, now=200.0) == []


def _cranks(records: list[TelemetryRecord]) -> dict[str, TelemetryRecord]:
    return {r.channel: r for r in records if r.channel.startswith("PWR_CRANK")}


def test_a_crank_is_recorded_once_at_its_own_time() -> None:
    records = PwrRecords()
    crank = {"cranks": [12500, 7400, 1400, 300], "crank_count": 1}
    assert not _cranks(records.take(_heartbeat(100.0), now=100.0))
    got = _cranks(records.take(_heartbeat(110.0, crank_age_s=4, **crank), now=110.0))
    assert got["PWR_CRANK_MIN_VOLTAGE"].value == 7.4
    assert got["PWR_CRANK_SECONDS"].timestamp.timestamp() == 106.0
    assert not _cranks(records.take(_heartbeat(111.0, crank_age_s=5, **crank), now=111.0))


def test_the_crank_the_pi_booted_through_counts_but_not_last_weeks() -> None:
    crank = {"cranks": [12500, 7400, 1400, 300], "crank_count": 1}
    assert _cranks(PwrRecords().take(_heartbeat(100.0, crank_age_s=30, **crank), now=100.0))
    assert not _cranks(PwrRecords().take(_heartbeat(100.0, crank_age_s=9000, **crank), now=100.0))


async def test_the_collector_reads_the_watchers_file(tmp_path: Path) -> None:
    path = tmp_path / "ups_status"
    queue: asyncio.Queue[TelemetryRecord] = asyncio.Queue()
    stop = asyncio.Event()
    task = asyncio.create_task(
        collect_pwr_board(path, queue, stop, clock=lambda: 100.0, period_s=0.01)
    )
    await asyncio.sleep(0.03)  # no file yet
    path.write_text(json.dumps(_heartbeat(100.0)))
    record = await asyncio.wait_for(queue.get(), timeout=5)
    stop.set()
    await task
    assert record.source == "sensor"


def test_the_collector_runs_only_with_the_board_configured() -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    assert _pwr_board_collectors(config) == []
    fitted = config.model_copy(
        update={"hardware": config.hardware.model_copy(update={"power_board": "1.0"})}
    )
    assert len(_pwr_board_collectors(fitted)) == 1
