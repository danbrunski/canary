"""The Pi's half of the CANary-PWR supervisor (PWR spec §P7, §P9).

``ups_shutdown_watch.py`` runs this when no X1202 answers and a CANary-PWR
does. It shares that watchdog's rules: system interpreter plus ``lgpio``, root,
independent of the daemon, and one JSON heartbeat in ``/run/canary/ups_status``.
It does four things:

* **Powers off when ~PWR_FAIL goes low** (GPIO6, high = OK). The supervisor has
  already judged crank dips, so there is no grace: about 25 s of bank is left.
  A keep-alive hold does not stop it, since the bank ends either way. What does
  is the Pi running from its own USB-C, seen as no current from the board.
* **Powers off on a low battery**: the board has flagged it (under 11.8 V for
  five minutes) and it has then stayed under ``PWR_LOW_BATTERY_VOLTS`` for
  ``PWR_LOW_BATTERY_GRACE``. A keep-alive hold stops this one.
* **Carries out the daemon's power-off requests** (idle shutdown). The daemon
  runs as ``canary`` and may not power the machine off itself.
* **Sends heartbeats** when ``PWR_WATCHDOG_S`` is set; the board power-cycles a
  Pi whose heartbeats stop. Off (0) until it has been tried on the bench.

The last step of a shutdown is announced to the board by
``systemd/canary-pwr-shutdown.py``, not here: only after the file systems are
unmounted is it safe to cut the 5 V.

Environment (systemd/ups-shutdown.service): PWR_WATCHDOG_S=0,
PWR_LOW_BATTERY_VOLTS=11.4, PWR_LOW_BATTERY_GRACE=300,
PWR_POWEROFF_REQUEST=/run/canary/poweroff_request.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import struct
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import Any

log = logging.getLogger("pwr_supervisor")

TOOL = Path(__file__).resolve().parent.parent / "hardware/canary-pwr-firmware/pwr_tool.py"

#: How often GPIO6 is looked at. Registers and the status file go at 1 Hz.
POLL_S = 0.2
#: Consecutive low samples that count: a glitch must not power the Pi off.
LOW_SAMPLES = 2
#: Below this the Pi is not running from the board (it idles above 0.5 A).
EXTERNAL_AMPS = 0.15
#: The Pi powers off below this. The board's own 11.8 V limit is the right one
#: for *starting* the Pi from a resting battery, and too high for a running one:
#: with the key on and the engine off the truck reads 11.8-12.4 V, and the Pi
#: shut down in the driveway at 11.7 (2026-12-29). It must stay below the 11.5 V
#: an ECU flash is allowed at (``min_battery_voltage``), or the Pi could power
#: off in the middle of one; tests/test_pwr_watch.py compares the two.
LOW_BATTERY_VOLTS = 11.4
#: Once counting, the battery must come back this far to stop the countdown, so
#: a reading that wobbles across the limit neither restarts nor cancels it.
LOW_BATTERY_CLEAR_VOLTS = 0.2
#: A request older than this is left over, not meant for now.
REQUEST_FRESH_S = 60.0


def load_tool(path: Path = TOOL) -> ModuleType:
    """``pwr_tool.py``: the one reader of the firmware's register map."""
    name = "canary_pwr_tool"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve annotations through it
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module


def find_board(attempts: int = 5, pause_s: float = 1.0) -> Any | None:
    """The board, or ``None``. It starts listening once the Pi's 3.3 V is up,
    long before this runs; the retries cover a busy bus."""
    try:
        tool = load_tool()
        board = tool.Board(tool.load_register_map())
    except (ImportError, OSError, ValueError) as exc:
        log.warning("CANary-PWR tool not usable: %s", exc)
        return None
    for attempt in range(attempts):
        try:
            if board.app_registers() is not None:
                return board
        except tool.ToolError as exc:
            log.info("no I2C bus for a CANary-PWR: %s", exc)
            return None
        if attempt + 1 < attempts:
            time.sleep(pause_s)
    return None


@dataclass
class PowerWatch:
    """When to power off, and what to say about it. No hardware."""

    low_battery_grace_s: float = 300.0
    low_battery_volts: float = LOW_BATTERY_VOLTS
    _low: int = field(default=0, init=False)
    _external: bool = field(default=False, init=False)
    _battery_low_at: float | None = field(default=None, init=False)
    state: str = field(default="input_present", init=False)
    reason: str | None = field(default=None, init=False)

    def seconds_lost(self, now: float) -> float:
        return 0.0 if self._battery_low_at is None else max(0.0, now - self._battery_low_at)

    def _battery_is_low(self, board: dict[str, Any]) -> bool:
        if not board["battery_low"] or board["input_gone"]:
            return False
        volts = board["battery_volts"]
        if volts is None:
            return True  # the flag is then all there is
        counting = self._battery_low_at is not None
        limit = self.low_battery_volts + (LOW_BATTERY_CLEAR_VOLTS if counting else 0.0)
        return bool(volts < limit)

    def update(
        self,
        *,
        line_low: bool,
        board: dict[str, Any] | None,
        keepalive_s: float,
        requested: bool,
        now: float,
    ) -> str | None:
        """One look. Returns why to power off now, or ``None``.

        ``board`` is :func:`pwr_block`'s, or ``None`` when the board did not
        answer; the ~PWR_FAIL line alone is then enough.
        """
        self.state, self.reason = "input_present", None

        self._low = self._low + 1 if line_low else 0
        if not line_low:
            self._external = False
        elif (
            board is not None and board["pi_amps"] is not None and board["pi_amps"] < EXTERNAL_AMPS
        ):
            # Held for the whole episode: the board itself goes silent when its
            # bank is empty, and that must not then read as a power failure.
            self._external = True
        if self._low >= LOW_SAMPLES:
            if self._external:
                self.state = "held_external_power"
            else:
                self.state, self.reason = "counting_down", "power_fail"
                return "the vehicle's 12 V is gone"

        if requested:
            self.state, self.reason = "counting_down", "requested"
            return "the daemon asked (parked)"

        if board is None:
            return None  # one missed read neither starts nor clears a countdown
        if not self._battery_is_low(board):
            self._battery_low_at = None
            return None
        if keepalive_s > 0:
            self._battery_low_at = None
            self.state, self.reason = "held_keepalive", "battery_low"
            return None
        if self._battery_low_at is None:
            self._battery_low_at = now
        self.state, self.reason = "counting_down", "battery_low"
        if now - self._battery_low_at >= self.low_battery_grace_s:
            return "the vehicle battery is low"
        return None


def pwr_block(summary: dict[str, Any]) -> dict[str, Any]:
    """The status file's ``pwr`` field, from ``pwr_tool.summarize``."""
    sup = summary["supervisor"]
    ltc = summary["ltc3350"]
    devices = summary["devices"]
    vin = summary["mcu_adc"]["vin"]
    return {
        "firmware": summary["firmware"],
        "build_id": summary["build_id"],
        #: Firmware 0.1 reports and switches nothing: a Pi that powers itself
        #: off on it stays off until somebody replugs it.
        "can_wake_pi": sup is not None,
        "battery_volts": None if vin is None else round(vin, 3),
        "pi_volts": round(summary["pi_5v"]["volts"], 3) if devices["ina226"] else None,
        "pi_amps": round(summary["pi_5v"]["amps"], 3) if devices["ina226"] else None,
        "bank_volts": round(ltc["meas_vcap"], 3) if devices["ltc3350"] else None,
        "battery_low": bool(sup and sup["flags"]["battery_low"]),
        "input_gone": bool(sup and sup["flags"]["input_gone"]),
        "supervisor": sup,
    }


def build_record(
    *,
    line_low: bool,
    board: dict[str, Any] | None,
    watch: PowerWatch,
    keepalive_s: float,
    now: float,
    now_wall: float,
) -> dict[str, Any]:
    """The heartbeat, with ``ups_shutdown_watch.build_status_record``'s keys.

    There is no battery on this board, so everything about a state of charge is
    ``None``. ``input_lost`` keeps its meaning: the vehicle's 12 V is not there.
    """
    input_lost: bool | None = line_low
    if board is not None:
        input_lost = line_low or board["input_gone"]
    elif not line_low:
        input_lost = None
    return {
        "source": "canary-pwr",
        "armed": True,
        "input_lost": input_lost,
        "on_battery": input_lost,
        "discharging": None,
        "discharge_rate_pct_per_hour": None,
        "min_discharge_rate_pct_per_hour": None,
        "soc_critical": None,
        "critical_soc_pct": None,
        "soc_hard_floor": None,
        "hard_floor_soc_pct": None,
        "shutdown_state": watch.state,
        "countdown_reason": watch.reason,
        "soc": None,
        "vcell": None,
        "seconds_lost": round(watch.seconds_lost(now), 1),
        "grace_s": 0.0 if watch.reason == "power_fail" else watch.low_battery_grace_s,
        "keepalive_remaining_s": round(keepalive_s, 1),
        "ts": now_wall,
        "pwr": board,
    }


def take_request(path: Path, *, now_wall: float) -> bool:
    """Whether the daemon asked for a power-off just now. Consumes the file."""
    try:
        age = now_wall - path.stat().st_mtime
        path.unlink()
    except OSError:
        return False
    if age > REQUEST_FRESH_S:
        log.warning("ignored a power-off request %.0f s old", age)
        return False
    return True


def send_heartbeat(board: Any, seconds: int) -> bool:
    consts = board.regmap.consts
    return bool(
        board.app_write(
            struct.pack("<BBH", consts["PWR_REG_COMMAND"], consts["PWR_CMD_HEARTBEAT"], seconds)
        )
    )


def run(
    board: Any,
    *,
    read_line: Callable[[], int],
    read_hold: Callable[[], float],
    write_status: Callable[[dict[str, Any]], None],
    poweroff: Callable[[], None],
    stopping: Callable[[], bool],
    request_file: Path,
    low_battery_grace_s: float = 300.0,
    low_battery_volts: float = LOW_BATTERY_VOLTS,
    watchdog_s: int = 0,
    keep_running: bool = False,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    tool = load_tool()
    new_watch = partial(
        PowerWatch,
        low_battery_grace_s=low_battery_grace_s,
        low_battery_volts=low_battery_volts,
    )
    watch = new_watch()
    take_request(request_file, now_wall=wall())  # none from before this start counts
    block: dict[str, Any] | None = None
    next_read = clock()
    next_beat = clock()
    beating = False
    try:
        while not stopping():
            now = clock()
            line_low = read_line() == 0
            fresh = now >= next_read or line_low
            if fresh:
                next_read = max(next_read + 1.0, now)  # on the second, without drift
                values = board.app_registers()
                block = None if values is None else pwr_block(tool.summarize(values, board.regmap))
            hold = read_hold()
            why = watch.update(
                line_low=line_low,
                board=block,
                keepalive_s=hold,
                requested=take_request(request_file, now_wall=wall()),
                now=now,
            )
            if fresh or why is not None:
                write_status(
                    build_record(
                        line_low=line_low,
                        board=block,
                        watch=watch,
                        keepalive_s=hold,
                        now=now,
                        now_wall=wall(),
                    )
                )
            if watchdog_s > 0 and now >= next_beat and block is not None and block["can_wake_pi"]:
                next_beat = now + watchdog_s / 4
                beating = send_heartbeat(board, watchdog_s) or beating
            if why is not None:
                log.warning("powering off: %s", why)
                poweroff()
                if not keep_running:
                    return 0
                watch = new_watch()
            sleep(POLL_S)
    finally:
        # A stopped watcher is not a hung Pi. During a shutdown too: the rest
        # of it may take longer than the timeout.
        if beating:
            send_heartbeat(board, 0)
    return 0


def main_from_watchdog(
    board: Any,
    *,
    pin: int,
    chip: int,
    read_hold: Callable[[], float],
    write_status: Callable[[dict[str, Any]], None],
    poweroff: Callable[[], None],
    stopping: Callable[[], bool],
    dry_run: bool,
) -> int:
    import lgpio  # type: ignore[import-not-found]  # noqa: PLC0415  (system python only)

    def setting(name: str, default: float) -> float:
        try:
            return float(os.environ.get(name, default))
        except ValueError:
            log.warning("%s is not a number; using %s", name, default)
            return default

    watchdog_s = int(min(max(setting("PWR_WATCHDOG_S", 0), 0), 0xFFFF))
    if 0 < watchdog_s < 20:
        log.warning("PWR_WATCHDOG_S=%d is too short to be safe; using 20", watchdog_s)
        watchdog_s = 20
    handle = lgpio.gpiochip_open(chip)
    try:
        # Pulled UP, unlike the X1202's line: the supervisor drives it low to
        # warn, and one that is in reset or its bootloader lets go of it.
        lgpio.gpio_claim_input(handle, pin, lgpio.SET_PULL_UP)
        log.info(
            "CANary-PWR watch armed: ~PWR_FAIL on GPIO%d, heartbeat watchdog %s%s",
            pin,
            f"{watchdog_s} s" if watchdog_s else "off",
            " [DRY-RUN]" if dry_run else "",
        )
        return run(
            board,
            read_line=lambda: int(lgpio.gpio_read(handle, pin)),
            read_hold=read_hold,
            write_status=write_status,
            poweroff=poweroff,
            stopping=stopping,
            request_file=Path(
                os.environ.get("PWR_POWEROFF_REQUEST", "/run/canary/poweroff_request")
            ),
            low_battery_grace_s=setting("PWR_LOW_BATTERY_GRACE", 300.0),
            low_battery_volts=setting("PWR_LOW_BATTERY_VOLTS", LOW_BATTERY_VOLTS),
            watchdog_s=watchdog_s,
            keep_running=dry_run,
        )
    finally:
        lgpio.gpiochip_close(handle)
