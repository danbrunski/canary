"""CANary-PWR's supervisor (hardware/canary-pwr-firmware/src/supervisor.c) in simulation.

The file under test is the one the board runs: the host C compiler builds it
into a shared library, and :class:`Rig` plays the truck, the CAN transceiver
and the Pi around it. The rig steps every 10 ms while the supervisor is awake
and naps 2 s when it may sleep, ending a nap early on a CAN or button edge, as
``main.c`` does. Numbers that decide a wake come from the Xterra's recorded
key-offs (``supervisor.h``).
"""

from __future__ import annotations

import ctypes
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from scripts.pwr_supervisor import PowerWatch
from src.paths import REPO_ROOT

SRC = REPO_ROOT / "hardware" / "canary-pwr-firmware" / "src"
UNKNOWN = 0xFFFF
STEP_MS = 10
NAP_MS = 2000

SHIM = """
#include "supervisor.h"
#include <stddef.h>
static struct sup s;
unsigned host_in_size(void) { return sizeof(struct sup_in); }
void host_init(uint32_t now) { sup_init(&s, now); }
unsigned host_step(const struct sup_in *in) {
    struct sup_out o;
    sup_step(&s, in, &o);
    return o.pi_off | (o.power_fail << 1) | (o.may_sleep << 2);
}
void host_heartbeat(uint32_t now, uint16_t t) { sup_heartbeat(&s, now, t); }
void host_going_down(uint32_t now, uint8_t k) { sup_going_down(&s, now, k); }
unsigned host_left(uint32_t now) { return sup_watchdog_left(&s, now); }
#define GET(n) uint32_t host_##n(void) { return s.n; }
GET(state) GET(wake) GET(off_cause) GET(flags) GET(state_s) GET(parked_s) GET(on_count)
GET(wd_cuts) GET(dips) GET(refusals) GET(cranks) GET(vin_min) GET(history_n) GET(history_s)
GET(crank_age_s)
uint32_t host_crank(unsigned i, unsigned j) { return s.crank[i][j]; }
uint32_t host_history(unsigned i) { return s.history[i]; }
"""

CONSTS = {
    name: int(value.rstrip("uU"), 0)
    for header in ("regs.h", "supervisor.h")
    for name, value in re.findall(
        r"^#define\s+((?:PWR|SUP)_\w+)\s+(0x[0-9A-Fa-f]+u?|\d+u?)\b",
        (SRC / header).read_text(),
        re.M,
    )
}
RUN, DIP, HOLDUP, HOLDOFF, PARKED, CYCLE = (
    CONSTS[f"PWR_STATE_{n}"] for n in ("RUN", "DIP", "HOLDUP", "HOLDOFF", "PARKED", "CYCLE")
)


class SupIn(ctypes.Structure):
    _fields_ = [
        ("now", ctypes.c_uint32),
        ("vin", ctypes.c_uint16),
        ("vin_fast", ctypes.c_uint16),
        ("pi3v3", ctypes.c_uint16),
        ("pi_ma", ctypes.c_uint16),
        ("bank", ctypes.c_uint16),
        ("pfo_low", ctypes.c_uint8),
        ("can_edge", ctypes.c_uint8),
        ("can_low", ctypes.c_uint8),
        ("button", ctypes.c_uint8),
        ("bus_stuck", ctypes.c_uint8),
    ]


@pytest.fixture(scope="module")
def lib(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Any]:
    compiler = shutil.which("gcc") or shutil.which("cc") or shutil.which("clang")
    if compiler is None:
        pytest.skip("no host C compiler")
    out = tmp_path_factory.mktemp("sup")
    (out / "shim.c").write_text(SHIM)
    subprocess.run(
        [compiler, "-std=gnu11", "-O1", "-Wall", "-Wextra", "-Werror", "-Wconversion", "-shared"]
        + ["-fPIC", f"-I{SRC}", str(SRC / "supervisor.c"), str(out / "shim.c")]
        + ["-o", str(out / "sup.so")],
        check=True,
        capture_output=True,
        text=True,
    )
    loaded = ctypes.CDLL(str(out / "sup.so"))
    assert loaded.host_in_size() == ctypes.sizeof(SupIn)
    yield loaded


class Rig:
    """The truck, the transceiver and the Pi. Change its attributes, then run()."""

    def __init__(self, lib: Any, *, start_ms: int = 0, one_long_low: bool = False) -> None:
        self.lib = lib
        self.t = start_ms
        self.vin = 12600
        self.bank = 10000
        self.traffic: Callable[[int], bool] = lambda ms: False
        self.button = 0
        self.stuck = 0
        self.rail_in_halt = False  # POWER_OFF_ON_HALT=0: 3.3 V stays up after a halt
        self.usb_c = False
        self.pi_boots = True
        self.pi = "booting"
        self.pi_at = self.t
        self.off = False
        self.fail = False
        self.sleep = False
        self.awake_ms = 0
        #: How the wake line looks under steady traffic with the 5 V off: False
        #: = pulses, True = held low, both readings of the TCAN1043 datasheet.
        self.one_long_low = one_long_low
        self.low_until = -1
        self.line_stuck_low = False
        self.states: list[int] = []
        self.obeys_power_fail = True
        lib.host_init(ctypes.c_uint32(self.t))
        self.run(100)

    def get(self, name: str) -> int:
        return int(getattr(self.lib, f"host_{name}")())

    @property
    def state(self) -> int:
        return self.get("state")

    def flag(self, name: str) -> bool:
        return bool(self.get("flags") >> CONSTS[f"PWR_FLAG_{name}"] & 1)

    # the Pi
    def _pi(self) -> tuple[int, int]:
        powered = not self.off or self.usb_c
        if not powered:
            self.pi = "dark"
        elif self.pi == "dark" and self.pi_boots:
            self.pi, self.pi_at = "booting", self.t
        if self.pi == "booting" and self.t - self.pi_at >= 200:
            self.pi = "up" if self.pi_boots else "dead"
        if self.pi == "up" and self.fail and self.obeys_power_fail:
            self.pi, self.pi_at = "stopping", self.t
        if self.pi == "stopping" and self.t - self.pi_at >= 6000:
            self.going_down()
            self.pi = "halted"
        if self.pi in ("up", "stopping"):
            return 3300, 900
        if self.pi == "halted" and self.rail_in_halt:
            return 3300, 240
        return 0, 20

    def going_down(self, kind: str = "OFF") -> None:
        self.lib.host_going_down(ctypes.c_uint32(self.t), CONSTS[f"PWR_DOWN_{kind}"])

    def shut_down(self, *, announced: bool = True) -> None:
        if announced:
            self.going_down()
        self.pi = "halted"

    def heartbeat(self, seconds: int) -> None:
        self.lib.host_heartbeat(ctypes.c_uint32(self.t), seconds)

    # the CAN wake line
    def _can(self, before: int) -> tuple[int, int]:
        if self.line_stuck_low:
            return 0, 1
        if not self.off:
            busy = self.traffic(self.t)
            return int(busy), int(busy and self.t // STEP_MS % 2 == 0)
        was_low = before < self.low_until
        edge = 0
        for ms in range(before + STEP_MS, self.t + 1, STEP_MS):
            if self.traffic(ms):
                if ms >= self.low_until and not was_low:
                    edge = 1
                if ms >= self.low_until or self.one_long_low:
                    edge = edge or int(ms >= self.low_until)
                    self.low_until = ms + 250
        return edge, int(self.t < self.low_until)

    def step(self) -> None:
        before = self.t
        if self.sleep:
            wake = before + NAP_MS
            for ms in range(before + STEP_MS, wake, STEP_MS):
                if self.traffic(ms) or self.button:
                    wake = ms
                    break
            self.t = wake
            self.awake_ms += 3
        else:
            self.t += STEP_MS
            self.awake_ms += STEP_MS
        edge, low = self._can(before)
        rail, ma = self._pi()
        known = self.vin != UNKNOWN
        if not known:
            rail = UNKNOWN  # one ADC measures both
        frame = SupIn(
            now=self.t & 0xFFFFFFFF,
            vin=self.vin,
            vin_fast=self.vin,
            pi3v3=rail,
            pi_ma=UNKNOWN if self.off else ma,
            bank=self.bank,
            pfo_low=int(known and self.vin < 8950),
            can_edge=edge,
            can_low=low,
            button=self.button,
            bus_stuck=self.stuck,
        )
        bits = self.lib.host_step(ctypes.byref(frame))
        self.off, self.fail, self.sleep = bool(bits & 1), bool(bits & 2), bool(bits & 4)
        assert not (self.sleep and not self.off), "the MCU may only sleep with the Pi off"
        if not self.states or self.states[-1] != self.state:
            self.states.append(self.state)

    def run(self, ms: int) -> None:
        end = self.t + ms
        while self.t < end:
            self.step()

    def run_until(self, state: int, limit_ms: int) -> int:
        start = self.t
        while self.state != state:
            assert self.t - start < limit_ms, f"state {self.state} after {limit_ms} ms"
            self.step()
        return self.t - start

    def burst(self, seconds: float, after: float = 0.0) -> None:
        begin = self.t + int(after * 1000)
        end = begin + int(seconds * 1000)
        self.traffic = lambda ms: begin <= ms < end

    def park(self) -> None:
        self.run(1000)
        self.shut_down()
        self.run_until(PARKED, 90_000)
        self.states.clear()


@pytest.fixture(params=[False, True], ids=["pulsed-wake-line", "held-wake-line"])
def rig(lib: Any, request: pytest.FixtureRequest) -> Rig:
    return Rig(lib, one_long_low=request.param)


def wake(rig: Rig) -> str:
    names = {v: k for k, v in CONSTS.items() if k.startswith("PWR_WAKE_")}
    return str(names[rig.get("wake")]).removeprefix("PWR_WAKE_")


def cause(rig: Rig) -> str:
    names = {v: k for k, v in CONSTS.items() if k.startswith("PWR_OFF_")}
    return str(names[rig.get("off_cause")]).removeprefix("PWR_OFF_")


# ---- sleep -------------------------------------------------------------------


def test_a_reset_leaves_the_pi_powered(rig: Rig) -> None:
    assert (rig.state, wake(rig), rig.off) == (RUN, "RESET", False)


@pytest.mark.parametrize("rail_in_halt", [False, True])
def test_an_announced_shutdown_cuts_the_power_and_parks(rig: Rig, rail_in_halt: bool) -> None:
    """A Pi 5 keeps its 3.3 V up in halt by default, so the rail alone is no signal."""
    rig.run(1000)
    rig.rail_in_halt = rail_in_halt
    rig.shut_down()
    took = rig.run_until(HOLDOFF, 10_000)
    assert took <= (3500 if rail_in_halt else 1000)
    assert rig.off and cause(rig) == "SHUTDOWN"
    assert 60_000 <= rig.run_until(PARKED, 90_000) <= 66_000


def test_a_pi_still_working_after_its_notice_gets_thirty_seconds(rig: Rig) -> None:
    rig.run(1000)
    rig.going_down()  # and keeps drawing 900 mA
    assert 29_900 <= rig.run_until(HOLDOFF, 40_000) <= 30_100


def test_an_unannounced_halt_is_seen_from_the_rail(rig: Rig) -> None:
    rig.run(1000)
    rig.shut_down(announced=False)
    assert rig.run_until(HOLDOFF, 10_000) >= CONSTS["SUP_HALT_MS"]
    assert cause(rig) == "HALTED"


def test_a_reboot_keeps_the_power_on(rig: Rig) -> None:
    rig.run(1000)
    rig.heartbeat(20)
    rig.going_down("REBOOT")
    rig.pi_boots, rig.pi = True, "dark"
    rig.off = False
    rig.pi, rig.pi_at = "booting", rig.t + 8000  # the rail is down for eight seconds
    rig.run(120_000)
    assert rig.states == [RUN] and not rig.off


def test_parked_the_mcu_is_almost_always_asleep(rig: Rig) -> None:
    rig.park()
    rig.awake_ms, start = 0, rig.t
    rig.run(3_600_000)
    assert rig.state == PARKED
    assert rig.awake_ms / (rig.t - start) < 0.002


def test_parked_past_the_wrap_of_the_millisecond_clock(lib: Any) -> None:
    rig = Rig(lib, start_ms=2**32 - 200_000)
    rig.park()
    rig.run(600_000)
    assert rig.state == PARKED and rig.get("parked_s") > 600
    rig.burst(20, after=5)
    rig.run(20_000)
    assert (rig.state, wake(rig)) == (RUN, "CAN")


# ---- wake --------------------------------------------------------------------


def test_key_on_wakes_the_pi_within_about_three_seconds(rig: Rig) -> None:
    rig.park()
    rig.burst(60)
    assert 3000 <= rig.run_until(RUN, 10_000) <= 3500
    assert wake(rig) == "CAN" and not rig.off


@pytest.mark.parametrize("seconds", [0.01, 0.2, 1.0, 2.0])
def test_the_short_bursts_after_a_key_off_do_not_wake_it(rig: Rig, seconds: float) -> None:
    rig.park()
    start = rig.t
    rig.traffic = lambda ms: (ms - start) % 30_000 < seconds * 1000
    rig.run(600_000)
    assert rig.states == [PARKED] and rig.off


def test_a_shutdown_with_the_key_on_stays_off_until_the_next_key_cycle(rig: Rig) -> None:
    rig.traffic = lambda ms: True
    rig.vin = 14200
    rig.run(1000)
    rig.shut_down()
    rig.run(1_800_000)
    assert rig.off, "traffic and charging voltage from the same drive are not a wake"
    rig.traffic, rig.vin = (lambda ms: False), 12700
    rig.run(120_000)
    assert rig.state == PARKED
    rig.burst(60)
    rig.run(5000)
    assert (rig.state, wake(rig)) == (RUN, "CAN")


def test_the_alternator_wakes_it_if_the_bus_did_not(rig: Rig) -> None:
    rig.park()
    rig.run(10_000)
    rig.vin = 14100
    assert rig.run_until(RUN, 12_000) >= 3000
    assert wake(rig) == "ALTERNATOR"


def test_surface_charge_is_not_an_alternator(rig: Rig) -> None:
    rig.vin = 13300
    rig.park()
    rig.run(600_000)
    assert rig.state == PARKED


def test_a_low_battery_refuses_the_bus_but_not_the_engine_or_the_button(rig: Rig) -> None:
    rig.park()
    rig.vin = 11600
    rig.burst(30)
    rig.run(60_000)
    assert rig.state == PARKED and rig.off
    assert rig.get("refusals") == 1 and rig.flag("BATTERY_LOW")
    rig.vin = 14000  # it started anyway
    rig.run(10_000)
    assert wake(rig) == "ALTERNATOR"
    rig.vin = 11600
    rig.park()
    rig.button = 1
    rig.run(200)
    assert (rig.state, wake(rig)) == (RUN, "BUTTON")


def test_a_wake_line_stuck_low_leaves_voltage_and_button(rig: Rig) -> None:
    rig.run(1000)
    rig.shut_down()
    rig.line_stuck_low = True
    rig.run_until(PARKED, 120_000)
    rig.run(600_000)
    assert rig.state == PARKED and rig.flag("CAN_DEAF")
    rig.vin = 14000
    rig.run(10_000)
    assert wake(rig) == "ALTERNATOR"
    assert rig.flag("CAN_DEAF"), "the Pi must be able to read it once it is up"


def test_usb_c_on_a_parked_board_brings_the_supervisor_back(rig: Rig) -> None:
    rig.park()
    rig.run(20_000)
    rig.usb_c = True
    rig.run(10_000)
    assert (rig.state, wake(rig)) == (RUN, "EXTERNAL")


# ---- crank, unplug -------------------------------------------------------------


def crank(rig: Rig, low_mv: int = 7500, ms: int = 1500, after_mv: int = 14200) -> None:
    rig.vin = low_mv
    rig.run(ms)
    rig.vin = after_mv
    rig.run(500)


def test_a_crank_is_carried_and_recorded(rig: Rig) -> None:
    rig.run(3000)
    crank(rig)
    assert not rig.fail and HOLDUP not in rig.states and rig.state == RUN
    assert rig.get("dips") == 1 and rig.get("cranks") == 1
    rest, low, ms, recover = (rig.lib.host_crank(0, j) for j in range(4))
    assert rest == pytest.approx(12600, abs=30)
    assert low == pytest.approx(7500, abs=60)
    assert ms == pytest.approx(1500, abs=50)
    assert recover < 500
    rig.run(60_000)
    assert 59 <= rig.get("crank_age_s") <= 61, "the Pi dates a crank by its age"


def test_a_crank_that_never_reaches_the_power_fail_level_is_still_recorded(rig: Rig) -> None:
    rig.run(3000)
    crank(rig, low_mv=10200, ms=900)
    assert rig.get("dips") == 0 and rig.get("cranks") == 1


def test_a_crank_that_does_not_start_the_engine_says_so(rig: Rig) -> None:
    rig.run(3000)
    crank(rig, after_mv=12400)
    rig.run(11_000)
    assert rig.lib.host_crank(0, 3) == UNKNOWN


def test_stopping_the_engine_is_not_a_crank(rig: Rig) -> None:
    rig.vin = 14200
    rig.run(20_000)
    rig.vin = 12700
    rig.run(60_000)
    assert rig.get("cranks") == 0


def test_an_unplug_warns_the_pi_at_once_and_replugging_brings_it_back(rig: Rig) -> None:
    rig.run(3000)
    rig.vin = 0
    assert rig.run_until(HOLDUP, 2000) <= 400
    assert rig.fail
    rig.run_until(HOLDOFF, 20_000)
    assert cause(rig) == "UNPLUGGED" and rig.off and not rig.fail
    rig.run(300_000)
    assert rig.off and rig.flag("INPUT_GONE")
    rig.vin = 12600
    rig.run(8000)
    assert (rig.state, wake(rig)) == (RUN, "INPUT")
    assert not rig.flag("INPUT_GONE")


def test_a_dip_longer_than_a_crank_shuts_the_pi_down_while_the_bank_can(rig: Rig) -> None:
    rig.run(1000)
    rig.vin = 7000
    assert 4900 <= rig.run_until(HOLDUP, 10_000) <= 5100
    rig.run_until(HOLDOFF, 20_000)
    assert cause(rig) == "LONG_DIP"


def test_a_bank_down_to_its_reserve_ends_the_dip_early(rig: Rig) -> None:
    rig.run(1000)
    rig.vin = 7000
    rig.run(500)
    rig.bank = 8900
    rig.run(50)
    assert rig.state == HOLDUP


def test_a_bank_that_was_never_full_does_not_turn_a_crank_into_a_shutdown(rig: Rig) -> None:
    rig.bank = 4000
    rig.run(1000)
    crank(rig)
    assert HOLDUP not in rig.states


def test_a_plug_knocked_loose_costs_a_restart_not_the_drive(rig: Rig) -> None:
    rig.traffic = lambda ms: True
    rig.vin = 14200
    rig.run(3000)
    rig.vin = 0
    rig.run(1500)
    rig.vin = 14200
    rig.run(4000)
    assert rig.state == RUN and not rig.fail
    rig.run(20_000)
    assert CYCLE in rig.states and (rig.state, wake(rig)) == (RUN, "CYCLE")
    assert rig.pi == "up"


# ---- a Pi that hangs or will not start ---------------------------------------


def test_a_silent_pi_is_power_cycled_once_and_must_arm_the_watchdog_again(rig: Rig) -> None:
    rig.run(1000)
    for _ in range(5):
        rig.heartbeat(60)
        rig.run(30_000)
    assert rig.states == [RUN]
    rig.run(40_000)
    assert CYCLE in rig.states and cause(rig) == "WATCHDOG" and rig.get("wd_cuts") == 1
    rig.run(3_600_000)
    assert rig.get("wd_cuts") == 1 and rig.state == RUN


def test_no_heartbeat_at_all_never_cuts_the_power(rig: Rig) -> None:
    rig.run(3_600_000)
    assert rig.states == [RUN]


def test_zero_seconds_disarms_and_a_wedged_bus_suspends(rig: Rig) -> None:
    rig.run(1000)
    rig.heartbeat(60)
    rig.heartbeat(0)
    rig.run(120_000)
    assert rig.states == [RUN]
    rig.heartbeat(60)
    rig.stuck = 1
    rig.run(300_000)
    assert rig.states == [RUN] and rig.flag("PI_BUS_STUCK")


def test_the_power_stays_off_long_enough_to_be_a_power_cycle(rig: Rig) -> None:
    rig.run(1000)
    rig.heartbeat(5)
    rig.run_until(CYCLE, 6000)
    assert rig.run_until(RUN, 20_000) >= 2990, "the Pi's own regulators need seconds"


def test_a_pi_that_never_starts_is_tried_three_times(lib: Any) -> None:
    rig = Rig(lib)
    rig.pi_boots, rig.pi = False, "dead"
    lib.host_init(ctypes.c_uint32(rig.t))
    rig.states.clear()
    rig.run(400_000)
    assert rig.states.count(CYCLE) == 2 and rig.state in (HOLDOFF, PARKED)
    assert cause(rig) == "NO_START"
    rig.pi_boots = True
    rig.burst(60, after=70)
    rig.run(80_000)
    assert rig.state == RUN and rig.pi == "up"


# ---- battery and history -------------------------------------------------------


def test_a_battery_resting_low_is_flagged_after_five_minutes(rig: Rig) -> None:
    rig.vin = 11700
    rig.run(290_000)
    assert not rig.flag("BATTERY_LOW")
    rig.run(20_000)
    assert rig.flag("BATTERY_LOW")
    rig.vin = 12300
    rig.run(100)
    assert not rig.flag("BATTERY_LOW")


def test_an_adc_dead_from_the_start_never_cuts_a_running_pi(lib: Any) -> None:
    """Not "the 3.3 V never came up": nothing measured it."""
    rig = Rig(lib)
    lib.host_init(ctypes.c_uint32(rig.t))
    rig.vin = UNKNOWN
    rig.states.clear()
    rig.run(600_000)
    assert rig.states == [RUN]


def test_a_dead_adc_leaves_the_can_wake_and_the_pi_alone(rig: Rig) -> None:
    rig.vin = UNKNOWN
    rig.run(600_000)
    assert rig.states == [RUN] and rig.flag("NO_VIN")
    rig.park()
    rig.burst(60)
    rig.run(5000)
    assert wake(rig) == "CAN"


def test_the_parked_history_thins_out_instead_of_filling(rig: Rig) -> None:
    rig.vin = 12800
    rig.park()
    for hour in range(48):
        rig.vin = 12800 - 10 * hour
        rig.run(3_600_000)
    n, every = rig.get("history_n"), rig.get("history_s")
    history = [rig.lib.host_history(i) for i in range(n)]
    assert CONSTS["PWR_HISTORY_COUNT"] / 2 <= n <= CONSTS["PWR_HISTORY_COUNT"]
    assert every * (n - 1) <= rig.get("parked_s") < every * (n + 1)
    assert history[0] == 12800 and history == sorted(history, reverse=True)
    assert rig.get("vin_min") == 12800 - 470
    expected = [12800 - 10 * max(0, (i * every - 65) // 3600) for i in range(n)]
    assert all(abs(a - b) <= 10 for a, b in zip(history, expected, strict=True))


# ---- both halves together --------------------------------------------------------


class WatchedRig(Rig):
    """The Pi's real decision logic (``PowerWatch``) in place of the scripted one."""

    def __init__(self, lib: Any) -> None:
        self.watch = PowerWatch()
        self.requested = False
        self.why: list[str] = []
        super().__init__(lib)
        self.obeys_power_fail = False

    def step(self) -> None:
        super().step()
        if self.pi == "booting":
            self.watch = PowerWatch()
        if self.pi != "up" or self.t % 200:
            return
        board = {
            "pi_amps": 0.9,
            "battery_low": self.flag("BATTERY_LOW"),
            "battery_volts": self.vin / 1000,
            "input_gone": self.flag("INPUT_GONE"),
        }
        why = self.watch.update(
            line_low=self.fail,
            board=board,
            keepalive_s=0.0,
            requested=self.requested,
            now=self.t / 1000,
        )
        if why is not None:
            self.requested = False
            self.why.append(why)
            self.pi, self.pi_at = "stopping", self.t


def test_a_day_with_the_truck(lib: Any) -> None:
    rig = WatchedRig(lib)
    # A drive, then parked: the daemon asks, the Pi halts, the board cuts.
    rig.traffic, rig.vin = (lambda ms: True), 14200
    rig.run(60_000)
    rig.traffic, rig.vin = (lambda ms: False), 12700
    rig.run(60_000)
    rig.requested = True
    rig.run(90_000)
    assert rig.state == PARKED and rig.off and cause(rig) == "SHUTDOWN"
    # Key on: up in seconds, and the crank does not take it down.
    rig.burst(600)
    rig.run(5000)
    assert wake(rig) == "CAN" and rig.pi == "up"
    crank(rig)
    rig.run(30_000)
    assert rig.pi == "up" and rig.get("cranks") == 1
    # Unplugged: a clean halt, well inside the bank's 25 s, then dark.
    at = rig.t
    rig.vin = 0
    rig.run_until(HOLDOFF, 25_000)
    assert rig.t - at < 10_000
    assert cause(rig) == "UNPLUGGED" and rig.pi in ("halted", "dark")
    # Plugged in again: the Pi returns.
    rig.run(60_000)
    rig.vin = 12600
    rig.run(10_000)
    assert wake(rig) == "INPUT" and rig.pi == "up"
    # Key on, engine off: under the wake limit, and the Pi stays up all the same.
    rig.traffic = lambda ms: False
    rig.vin = 11600
    rig.run(640_000)
    assert rig.pi == "up" and not rig.off and rig.flag("BATTERY_LOW")
    # Left like that the battery sags on, and the Pi goes before the starter does.
    rig.vin = 11300
    rig.run(640_000)
    assert rig.off and [why.split()[-1] for why in rig.why] == ["(parked)", "gone", "low"]
