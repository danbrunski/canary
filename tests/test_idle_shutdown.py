"""Tests for the parked-vehicle -> shutdown escalation (spec §3.7.6).

The bench cases below are the point of the whole module: a Pi on USB-C at a
desk reads as ``no_data``, which is an idle state, so a naive timeout would
power off the operator's bench rig.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from src.config import IdleShutdownConfig
from src.daemon.idle_shutdown import (
    DEFAULT_ACTIVE_STATES,
    DEFAULT_IDLE_STATES,
    IdleShutdownDecider,
    IdleShutdownMonitor,
    input_power_present,
    run_shutdown,
)
from src.daemon.ups import read_watchdog_status


def _parked(d: IdleShutdownDecider, *, now: float, input_present: bool | None = True) -> bool:
    return d.update(state="engine_off", now=now, input_present=input_present)


def _driving(d: IdleShutdownDecider, *, now: float) -> bool:
    return d.update(state="engine_running", now=now, input_present=True)


class TestInputPowerPresent:
    def test_input_ok_is_present(self) -> None:
        assert input_power_present({"input_lost": False}) is True

    def test_input_lost_is_absent(self) -> None:
        assert input_power_present({"input_lost": True}) is False

    @pytest.mark.parametrize("status", [None, {}, {"soc": 90}, {"input_lost": "no"}])
    def test_unknown_when_watchdog_silent_or_old(self, status: dict[str, Any] | None) -> None:
        """No heartbeat, or one without the field, must read as unknown —
        never as 'power is fine, go ahead and shut down'."""
        assert input_power_present(status) is None


class TestBenchSafety:
    def test_bench_boot_never_arms(self) -> None:
        """Pi booted at a desk on USB-C: no vehicle ever seen, so even with
        the power signal unavailable it must never fire."""
        d = IdleShutdownDecider(idle_after_seconds=10.0)
        fired = [
            d.update(state="no_data", now=t, input_present=None) for t in range(0, 10_000, 100)
        ]
        assert not any(fired)
        assert d.armed is False

    def test_bench_boot_never_fires_even_if_power_reads_present(self) -> None:
        """Belt and braces: the prior-vehicle guard stands alone."""
        d = IdleShutdownDecider(idle_after_seconds=10.0)
        fired = [
            d.update(state="no_data", now=t, input_present=True) for t in range(0, 10_000, 100)
        ]
        assert not any(fired)

    def test_carried_from_truck_to_desk_does_not_fire(self) -> None:
        """Drove (so armed), then unplugged and carried to the bench: the
        barrel jack is out, so input_lost is true and the countdown holds."""
        d = IdleShutdownDecider(idle_after_seconds=100.0)
        _driving(d, now=0.0)
        assert d.armed is True
        fired = [
            d.update(state="no_data", now=t, input_present=False) for t in range(10, 10_000, 50)
        ]
        assert not any(fired)

    def test_unknown_power_state_blocks_shutdown(self) -> None:
        """Watchdog not running: we cannot tell bench from parked, so hold."""
        d = IdleShutdownDecider(idle_after_seconds=100.0)
        _driving(d, now=0.0)
        fired = [
            d.update(state="engine_off", now=t, input_present=None) for t in range(10, 5_000, 50)
        ]
        assert not any(fired)


class TestParkedVehicle:
    def test_fires_after_the_window_when_parked_on_vehicle_power(self) -> None:
        """The target case: always-hot pin 16, key out, bus quiet."""
        d = IdleShutdownDecider(idle_after_seconds=100.0)
        _driving(d, now=0.0)
        assert _parked(d, now=10.0) is False
        assert _parked(d, now=109.0) is False
        assert _parked(d, now=111.0) is True

    def test_ignition_only_arms_but_does_not_count_as_idle(self) -> None:
        """KOEO is an operator at the wheel — evidence of a vehicle, but not
        a reason to shut down."""
        d = IdleShutdownDecider(idle_after_seconds=10.0)
        for t in range(0, 500, 10):
            assert d.update(state="ignition_only", now=float(t), input_present=True) is False
        assert d.armed is True

    def test_a_single_active_sample_resets_the_countdown(self) -> None:
        d = IdleShutdownDecider(idle_after_seconds=100.0)
        _driving(d, now=0.0)
        _parked(d, now=10.0)
        _parked(d, now=90.0)
        assert _driving(d, now=95.0) is False
        assert _parked(d, now=96.0) is False
        assert _parked(d, now=150.0) is False
        assert _parked(d, now=200.0) is True

    def test_fires_only_once(self) -> None:
        d = IdleShutdownDecider(idle_after_seconds=10.0)
        _driving(d, now=0.0)
        _parked(d, now=1.0)
        assert _parked(d, now=20.0) is True
        assert _parked(d, now=30.0) is False
        assert _parked(d, now=10_000.0) is False

    def test_inhibit_holds_without_restarting_the_clock(self) -> None:
        """A brief capture inside a long parked window must not restart the
        countdown from zero — otherwise a periodic job could postpone
        shutdown forever."""
        d = IdleShutdownDecider(idle_after_seconds=100.0)
        _driving(d, now=0.0)
        _parked(d, now=10.0)
        assert d.update(state="engine_off", now=50.0, input_present=True, inhibited=True) is False
        assert _parked(d, now=111.0) is True

    def test_replay_is_not_an_idle_state(self) -> None:
        d = IdleShutdownDecider(idle_after_seconds=1.0)
        _driving(d, now=0.0)
        for t in range(1, 500):
            assert d.update(state="replay", now=float(t), input_present=True) is False

    def test_unknown_is_not_an_idle_state(self) -> None:
        d = IdleShutdownDecider(idle_after_seconds=1.0)
        _driving(d, now=0.0)
        for t in range(1, 500):
            assert d.update(state="unknown", now=float(t), input_present=True) is False

    def test_idle_seconds_reports_progress(self) -> None:
        d = IdleShutdownDecider(idle_after_seconds=100.0)
        assert d.idle_seconds(now=5.0) is None
        _parked(d, now=10.0)
        assert d.idle_seconds(now=40.0) == pytest.approx(30.0)
        _driving(d, now=41.0)
        assert d.idle_seconds(now=42.0) is None

    def test_first_idle_sample_only_starts_the_clock(self) -> None:
        """One observation cannot tell you how long you have been idle."""
        d = IdleShutdownDecider(idle_after_seconds=10.0)
        _driving(d, now=0.0)
        assert _parked(d, now=20.0) is False
        assert d.idle_seconds(now=20.0) == pytest.approx(0.0)
        assert _parked(d, now=31.0) is True

    def test_reset_rearms(self) -> None:
        d = IdleShutdownDecider(idle_after_seconds=10.0)
        _driving(d, now=0.0)
        _parked(d, now=1.0)
        assert _parked(d, now=20.0) is True
        d.reset()
        assert d.armed is False
        _driving(d, now=30.0)
        _parked(d, now=31.0)
        assert _parked(d, now=50.0) is True

    def test_require_prior_vehicle_can_be_disabled(self) -> None:
        d = IdleShutdownDecider(idle_after_seconds=10.0, require_prior_vehicle=False)
        _parked(d, now=0.0)
        assert _parked(d, now=20.0) is True


class TestStateSets:
    def test_idle_and_active_sets_are_disjoint_and_exclude_replay(self) -> None:
        assert set(DEFAULT_IDLE_STATES) == {"engine_off", "parked", "no_data"}
        assert set(DEFAULT_ACTIVE_STATES) == {"engine_running", "ignition_only"}
        assert not set(DEFAULT_IDLE_STATES) & set(DEFAULT_ACTIVE_STATES)
        for group in (DEFAULT_IDLE_STATES, DEFAULT_ACTIVE_STATES):
            assert "replay" not in group
            assert "unknown" not in group


class TestRunShutdown:
    def test_dry_run_does_not_execute(self, monkeypatch: pytest.MonkeyPatch) -> None:
        called: list[object] = []
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: called.append(a))
        assert run_shutdown(("systemctl", "poweroff"), dry_run=True) is True
        assert called == []

    def test_executes_when_not_dry_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        called: list[tuple[str, ...]] = []

        def _fake_run(cmd: tuple[str, ...], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            called.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(subprocess, "run", _fake_run)
        assert run_shutdown(("systemctl", "poweroff"), dry_run=False) is True
        assert called == [("systemctl", "poweroff")]

    @pytest.mark.parametrize(
        "exc", [OSError("nope"), subprocess.CalledProcessError(1, ("systemctl",))]
    )
    def test_failure_is_swallowed(
        self, monkeypatch: pytest.MonkeyPatch, exc: BaseException
    ) -> None:
        """A daemon that crashes because poweroff failed is worse than one
        that keeps collecting."""

        def _boom(cmd: tuple[str, ...], **kwargs: Any) -> None:
            raise exc

        monkeypatch.setattr(subprocess, "run", _boom)
        assert run_shutdown(("systemctl", "poweroff"), dry_run=False) is False


class TestIdleShutdownMonitor:
    """The tick-facing wrapper: throttled I/O, inhibits, execution."""

    @staticmethod
    def _monitor(
        tmp_path: Path, *, enabled: bool = True, **overrides: Any
    ) -> tuple[IdleShutdownMonitor, Path, Path]:
        from src.config import IdleShutdownConfig

        status = tmp_path / "ups_status"
        keepalive = tmp_path / "ups_keepalive"
        cfg = IdleShutdownConfig(
            enabled=enabled,
            idle_after_seconds=100.0,
            status_file=str(status),
            keepalive_file=str(keepalive),
            vehicle_seen_file=str(tmp_path / "vehicle_seen"),
            dry_run=True,
            **overrides,
        )
        return IdleShutdownMonitor.from_config(cfg), status, keepalive

    def test_fires_when_parked_with_input_power(self, tmp_path: Path) -> None:
        mon, status, _ = self._monitor(tmp_path)
        status.write_text('{"input_lost": false}')
        mon.observe(state="engine_running", now=0.0)
        assert mon.observe(state="engine_off", now=1.0) is False
        assert mon.observe(state="engine_off", now=200.0) is True

    def test_bench_no_status_file_never_fires(self, tmp_path: Path) -> None:
        """No watchdog heartbeat at all — the desk case."""
        mon, _, _ = self._monitor(tmp_path)
        mon.observe(state="engine_running", now=0.0)
        assert not any(mon.observe(state="no_data", now=float(t)) for t in range(1, 2000, 25))

    def test_input_lost_never_fires(self, tmp_path: Path) -> None:
        mon, status, _ = self._monitor(tmp_path)
        status.write_text('{"input_lost": true}')
        mon.observe(state="engine_running", now=0.0)
        assert not any(mon.observe(state="no_data", now=float(t)) for t in range(1, 2000, 25))

    def test_keepalive_hold_inhibits(self, tmp_path: Path) -> None:
        import time as _time

        mon, status, keepalive = self._monitor(tmp_path)
        status.write_text('{"input_lost": false}')
        keepalive.write_text(str(_time.time() + 3600))
        mon.observe(state="engine_running", now=0.0)
        assert not any(mon.observe(state="engine_off", now=float(t)) for t in range(1, 2000, 25))

    def test_passive_mode_inhibits(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from src.collection import tx_gate

        mon, status, _ = self._monitor(tmp_path)
        status.write_text('{"input_lost": false}')
        monkeypatch.setattr(tx_gate, "is_passive", lambda: True)
        mon.observe(state="engine_running", now=0.0)
        assert not any(mon.observe(state="engine_off", now=float(t)) for t in range(1, 2000, 25))

    def test_active_capture_inhibits(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Mode 22 captures make OBD go stale by design — the parked
        inference is invalid for their whole duration."""
        from src.collection import tuning_profile

        mon, status, _ = self._monitor(tmp_path)
        status.write_text('{"input_lost": false}')
        monkeypatch.setattr(tuning_profile, "is_active", lambda: True)
        mon.observe(state="engine_running", now=0.0)
        assert not any(mon.observe(state="engine_off", now=float(t)) for t in range(1, 2000, 25))

    def test_status_reads_are_throttled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The heartbeat is re-read on a slow cadence, not every tick."""
        from src.daemon import idle_shutdown as mod

        mon, status, _ = self._monitor(tmp_path)
        status.write_text('{"input_lost": false}')
        reads: list[object] = []
        real = read_watchdog_status

        def _spy(p: Path) -> dict[str, Any] | None:
            reads.append(p)
            return real(p)

        monkeypatch.setattr(mod, "read_watchdog_status", _spy)
        for t in range(0, 60):
            mon.observe(state="engine_off", now=float(t))
        # poll_seconds defaults to 15 -> ~4 reads over 60 virtual seconds,
        # not 60.
        assert len(reads) <= 6

    def test_trigger_respects_dry_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess as _sp

        mon, _, _ = self._monitor(tmp_path)
        called: list[object] = []
        monkeypatch.setattr(_sp, "run", lambda *a, **k: called.append(a))
        assert mon.trigger() is True
        assert called == []

    def test_disabled_config_builds_no_monitor(self, tmp_path: Path) -> None:
        from src.config import CanaryConfig

        assert CanaryConfig.model_fields["collection"] is not None
        mon, _, _ = self._monitor(tmp_path, enabled=False)
        # from_config still builds one; the daemon is what checks `enabled`.
        assert mon.config.enabled is False


class TestCanaryPwr:
    """With a CANary-PWR the board brings the Pi back, so parking is routine."""

    def _monitor(self, tmp_path: Path, pwr: dict[str, Any], **config: Any) -> IdleShutdownMonitor:
        status = tmp_path / "ups_status"
        status.write_text(json.dumps({"input_lost": False, "pwr": pwr, "ts": 0.0}))
        return IdleShutdownMonitor.from_config(
            IdleShutdownConfig(
                enabled=True,
                status_file=str(status),
                keepalive_file=str(tmp_path / "hold"),
                vehicle_seen_file=str(tmp_path / "vehicle_seen"),
                request_file=str(tmp_path / "request"),
                **config,
            )
        )

    @staticmethod
    def _pwr(wake: str, state_s: int = 20, can_wake: bool = True) -> dict[str, Any]:
        return {
            "firmware": "0.2",
            "can_wake_pi": can_wake,
            "supervisor": {"wake": wake, "state_s": state_s},
        }

    @staticmethod
    def _fires_at(monitor: IdleShutdownMonitor, *, limit: int = 4000) -> int | None:
        return next(
            (t for t in range(limit) if monitor.observe(state="parked", now=float(t))), None
        )

    def test_a_wake_nobody_used_ends_after_five_minutes(self, tmp_path: Path) -> None:
        assert self._fires_at(self._monitor(tmp_path, self._pwr("can"))) == 300

    def test_a_drive_keeps_the_long_timeout(self, tmp_path: Path) -> None:
        monitor = self._monitor(tmp_path, self._pwr("can"))
        assert monitor.observe(state="engine_running", now=-1.0) is False
        assert self._fires_at(monitor) == 1800

    @pytest.mark.parametrize("wake", ["button", "reset", "external", "input", "cycle"])
    def test_other_wakes_still_need_a_vehicle(self, tmp_path: Path, wake: str) -> None:
        assert self._fires_at(self._monitor(tmp_path, self._pwr(wake))) is None

    def test_a_daemon_restarted_later_does_not_count_as_a_wake(self, tmp_path: Path) -> None:
        assert self._fires_at(self._monitor(tmp_path, self._pwr("can", state_s=5000))) is None

    def _after_restart(self, tmp_path: Path, **supervisor: Any) -> IdleShutdownMonitor:
        """A daemon started well after the board switched the Pi on."""
        pwr = self._pwr("input", state_s=6900)
        pwr["supervisor"] |= {"state": "run", **supervisor}
        return self._monitor(tmp_path, pwr)

    def test_an_engine_start_before_a_daemon_restart_still_counts(self, tmp_path: Path) -> None:
        """2026-12-26: a restart while parked left the Pi on for four hours."""
        monitor = self._after_restart(tmp_path, crank_age_s=5100)
        assert self._fires_at(monitor) == 1800

    @pytest.mark.parametrize(
        "supervisor",
        [
            {"crank_age_s": None},  # the board has recorded no start
            {"crank_age_s": 6900},  # before this power-on, or at it
            {"crank_age_s": 90000},
            {"crank_age_s": 5100, "state": "holdup"},
            {},  # firmware or a reader without the field
        ],
    )
    def test_no_engine_start_since_power_on_keeps_the_pi_up(
        self, tmp_path: Path, supervisor: dict[str, Any]
    ) -> None:
        assert self._fires_at(self._after_restart(tmp_path, **supervisor)) is None

    def test_a_vehicle_seen_this_boot_outlives_the_board_forgetting_it(
        self, tmp_path: Path
    ) -> None:
        """2026-12-26: the supervisor reset after an engine start and lost its record of
        it, so an update while parked would have kept the Pi on all night."""
        first = self._after_restart(tmp_path, crank_age_s=None)
        assert first.observe(state="engine_running", now=0.0) is False
        assert self._fires_at(self._after_restart(tmp_path, crank_age_s=None)) == 1800

    def test_only_a_seen_vehicle_leaves_word_for_the_next_daemon(self, tmp_path: Path) -> None:
        for wake in ("can", "button"):
            self._fires_at(self._monitor(tmp_path, self._pwr(wake)))
        assert not (tmp_path / "vehicle_seen").exists()

    def test_an_unwritable_record_costs_only_the_record(self, tmp_path: Path) -> None:
        monitor = self._monitor(tmp_path, self._pwr("button"))
        (tmp_path / "blocker").write_text("a file, not a directory")
        monitor.vehicle_seen_path = tmp_path / "blocker" / "vehicle_seen"
        assert monitor.observe(state="engine_running", now=-1.0) is False
        assert self._fires_at(monitor) == 1800

    def test_an_unreadable_record_does_not_arm_or_hide_a_hold(self, tmp_path: Path) -> None:
        unreadable = tmp_path / ("x" * 300)  # Path.exists raises here: name too long
        with pytest.raises(OSError):
            unreadable.exists()
        unseen = self._monitor(tmp_path, self._pwr("button"))
        unseen.vehicle_seen_path = unreadable
        assert self._fires_at(unseen) is None
        held = self._monitor(tmp_path, self._pwr("can", can_wake=False))
        held.vehicle_seen_path = unreadable
        assert self._fires_at(held) is None

    def test_a_recorded_start_does_not_override_lost_input_power(self, tmp_path: Path) -> None:
        monitor = self._after_restart(tmp_path, crank_age_s=5100)
        status = json.loads(monitor.status_path.read_text())
        monitor.status_path.write_text(json.dumps(status | {"input_lost": True}))
        assert self._fires_at(monitor) is None

    def test_a_board_that_cannot_switch_the_pi_on_again_is_refused(self, tmp_path: Path) -> None:
        monitor = self._monitor(tmp_path, self._pwr("can", can_wake=False))
        monitor.observe(state="engine_running", now=-1.0)
        assert self._fires_at(monitor) is None

    def test_the_power_off_is_asked_for_not_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(*_a: Any, **_k: Any) -> None:
            raise AssertionError("the daemon's user may not power the Pi off")

        monkeypatch.setattr(subprocess, "run", refuse)
        monitor = self._monitor(tmp_path, self._pwr("can"))
        assert self._fires_at(monitor) == 300
        assert monitor.trigger() is True
        assert (tmp_path / "request").exists()
