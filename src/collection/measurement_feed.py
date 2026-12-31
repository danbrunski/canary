"""Arming the measurement feed, and stopping it (H10.12).

``canary-adc`` (``rust/canary_acq``, ``feed.rs``) sends pressure ratio and charge
temperature on the vehicle's bus every 10 ms, on time whatever this daemon is
doing. Whether it may is decided here, and only the operator arms it.

**The permission runs out by itself.** While armed, a thread allows the program
to send for :data:`PERMIT_SECONDS` at a time and renews that several times over.
A daemon that stalls longer, crashes or restarts has thereby stopped the feed.
Nothing stores that it was armed, so it stays off until the operator arms it
again. The same holds when the program goes away.

**When it holds.** Armed is not sending. Each :data:`CHECK_SECONDS` the thread
asks:

* :func:`src.collection.tx_gate.is_passive`: the operator's passive switch, and
  every claim on the ECM session: a flash, a repair, a backup, another tester,
  CANary's own K-line reader. A holder added later stops it too.
* whether a replay is running. The daemon then shows a stored drive as if it
  were now.
* whether another module has been heard in the last :data:`QUIET_SECONDS`, so
  that the feed adds nothing to a bus that is going to sleep.

It resumes when the reason has passed. The answer to a hold comes once no later
frame can be handed over.

**One frame can outlast all of this.** The last one handed over cannot be taken
back. If no module acknowledges it, the controller repeats it until one does: it
may keep a bus busy that was going to sleep, and whoever wakes first receives it,
however old, with status ``measured``. Listeners discard what comes right after a
silence (:class:`~src.vehicle.measurement_feed.FeedReader`). ``in_flight`` in
:meth:`MeasurementFeed.snapshot` says that one is waiting. ``canary-adc`` remembers
it across a disarming, so arming again does not put a second one beside it.

**The barometer is what a collector read,** taken from the record as it enters the
daemon's queue (:meth:`MeasurementFeed.note`). A replay's rows enter behind that
door, and carry a mark besides. The daemon's newest *value* would not do: during
a replay that is the stored drive's, dated now.

The frame is data (:mod:`src.vehicle.measurement_feed`), and so are the sensor's
scales. This module turns them into the text ``feed_values.rs`` reads. Frames the
feed sends are left out of recordings (:mod:`src.collection.private_traffic`):
the readings in them are stored already, and "no capture has shown this id" has
to stay true.
"""

from __future__ import annotations

import logging
import math
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from src.collection import private_traffic, tx_gate
from src.collection.ads8688a import RANGES
from src.collection.vehicle_power import VEHICLE_POWER, VehiclePower
from src.config import CanaryConfig, HatAdcConfig
from src.decode.hat_adc_board import (
    CODES,
    HatAdcBoard,
    load_hat_adc_board,
    port_ratio_channel,
    port_resistance_channel,
)
from src.refusal import ReasonedRefusal
from src.telemetry import OBD_SOURCE, REPLAY_SOURCE_AT_KEY, SENSOR_SOURCE, TelemetryRecord
from src.vehicle.charge_air import (
    NOMINAL_SUPPLY_VOLTS,
    ChargeAirOverrideError,
    ChargeAirSensor,
    current_scale,
    load_charge_air_sensor,
)
from src.vehicle.measurement_feed import FeedFrame, FeedFrameError, load_feed_frame

log = logging.getLogger(__name__)

#: ``VERSION`` in ``feed_values.rs``.
SETUP_VERSION: Final = 1
#: How long the program may go on without hearing from this daemon. Longer than
#: any pause measured since H10.2 (48 ms), so an ordinary one leaves no gap.
PERMIT_SECONDS = 0.2
RENEW_SECONDS = 0.05
#: How often the reasons to hold are looked at.
CHECK_SECONDS = 0.01
#: No module heard for this long, and nothing more is sent. The Xterra's bus
#: carries over a thousand frames a second while it is awake.
QUIET_SECONDS = 0.3
#: While it holds, the program is still asked for its counters this often.
_IDLE_SECONDS = 1.0
_ANSWER_SECONDS = 0.5
_ANSWER_BYTES = 4096
#: ``private_traffic``'s name for the feed's frames.
OWNER: Final = "measurement_feed"
#: Barometric pressure on any road, and then some.
BARO_KPA = (50.0, 110.0)
BARO_CHANNEL = "BAROMETRIC_PRESSURE"

#: Whether a runtime replay is running.
Replaying = Callable[[], bool]


class FeedRefusedError(ReasonedRefusal, RuntimeError):
    """The feed cannot be armed, and why."""


# -- what the program is told --------------------------------------------------


def _affine(volts: Callable[[float], float], lsb: float) -> tuple[float, float]:
    """``volts`` of a code, as gain per code and offset: the front end is linear."""
    offset = volts(0.0)
    return (volts((CODES - 1) * lsb) - offset) / (CODES - 1), offset


def _adc_lines(
    board: HatAdcBoard, sensor: ChargeAirSensor, slope: float, offset: float
) -> dict[str, object]:
    """The board map and the sensor's file, reduced to one reading's arithmetic."""
    lsb = board.full_scale_volts / CODES
    pressure, temperature = sensor.pressure, sensor.temperature
    volts_ports = {f"{SENSOR_SOURCE}:{port_ratio_channel(p.name)}": p for p in board.voltage_ports}
    ohms_ports = {
        f"{SENSOR_SOURCE}:{port_resistance_channel(p.name)}": p for p in board.resistive_ports
    }
    volts_port = volts_ports.get(pressure.ratio_channel)
    ohms_port = ohms_ports.get(temperature.resistance_channel)
    if volts_port is None or ohms_port is None:
        raise FeedRefusedError(
            "sensor_not_on_adc",
            f"{pressure.ratio_channel} and {temperature.resistance_channel} are not both ports "
            f"of the HAT's ADC ({sorted([*volts_ports, *ohms_ports])})",
        )
    p_gain, p_offset = _affine(
        lambda v: board.node_volts(
            v, series_ohms=volts_port.series_ohms, match_ohms=volts_port.match_ohms
        ),
        lsb,
    )
    t_gain, t_offset = _affine(
        lambda v: board.node_volts(
            v, series_ohms=ohms_port.series_ohms, match_ohms=ohms_port.match_ohms
        ),
        lsb,
    )
    s_gain, s_offset = _affine(board.sensor_supply_volts, lsb)
    low, high = sensor.diagnostic_window_v
    warmest_first = sorted(temperature.table_ohm_degc)
    return {
        "range": RANGES[board.range].code,
        "pressure_input": volts_port.input,
        "pressure_gain": p_gain,
        "pressure_offset_volts": p_offset,
        "temp_port_input": ohms_port.input,
        "temp_port_gain": t_gain,
        "temp_port_offset_volts": t_offset,
        "supply_input": board.sensor_supply.input,
        "supply_gain": s_gain,
        "supply_offset_volts": s_offset,
        "supply_min_volts": board.sensor_supply.min_volts,
        "sensor_ratio_min": low / NOMINAL_SUPPLY_VOLTS,
        "sensor_ratio_max": high / NOMINAL_SUPPLY_VOLTS,
        "kpa_per_ratio": slope * NOMINAL_SUPPLY_VOLTS,
        "kpa_offset": offset,
        "pull_up_ohms": ohms_port.pull_up_ohms,
        "adc_path_ohms": ohms_port.series_ohms + board.adc_input_ohms,
        "bias_volts": board.adc_input_bias_volts,
        "open_above_ohms": ohms_port.open_above_ohms,
        "table_ohm_degc": ",".join(f"{ohm!r}:{degc!r}" for ohm, degc in warmest_first),
    }


def setup_text(frame: FeedFrame, interface: str, adc: dict[str, object] | None) -> str:
    """``frame`` and its source as ``Setup::decode`` reads them. No ``adc`` is a
    synthetic source: there is no third kind."""
    codes = frame.status.codes()
    lines: dict[str, object] = {
        "version": SETUP_VERSION,
        "interface": interface,
        "id": frame.frame.id,
        "length": frame.frame.length,
        "period_us": round(frame.frame.period_ms * 1000),
        "ratio_byte": frame.pressure_ratio.byte,
        "ratio_scale": frame.pressure_ratio.scale,
        "ratio_offset": frame.pressure_ratio.offset,
        "temp_byte": frame.charge_temp_c.byte,
        "temp_scale": frame.charge_temp_c.scale,
        "temp_offset": frame.charge_temp_c.offset,
        "status_byte": frame.status.byte,
        "counter_byte": frame.counter.byte,
        "checksum_byte": frame.checksum.byte,
        "no_reading": frame.no_reading,
        **{f"code_{name}": code for name, code in codes.items()},
        "stale_after_us": round(frame.stale_after_ms * 1000),
        "baro_stale_after_us": round(frame.baro_stale_after_s * 1_000_000),
        "source": "synthetic" if adc is None else "adc",
        **(adc or {}),
    }
    return "\n".join(f"{key} {value}" for key, value in lines.items())


@dataclass(frozen=True)
class FeedOrder:
    """Everything arming needs, worked out from the config beforehand."""

    setup: str
    socket: Path
    can_id: int
    source: str
    #: How far the sensor's scales can be trusted (``charge_air_sensor.yaml``).
    scale_status: dict[str, str] = field(default_factory=dict)


def order_for(config: CanaryConfig) -> FeedOrder:
    """What ``config`` would send, or :class:`FeedRefusedError`."""
    feed = config.hardware.measurement_feed
    if not feed.enabled:
        raise FeedRefusedError(
            "not_enabled", "hardware.measurement_feed.enabled is false in this config"
        )
    if config.collection.replay_session:
        raise FeedRefusedError(
            "replay", "this daemon replays a stored session (collection.replay_session)"
        )
    try:
        frame = load_feed_frame(config)
        adc: dict[str, object] | None = None
        status: dict[str, str] = {}
        if feed.source == "adc":
            adc, status = _adc_source(config, config.hardware.hat_adc)
    except FileNotFoundError as exc:
        raise FeedRefusedError("no_vehicle_data", str(exc)) from exc
    except FeedFrameError as exc:
        raise FeedRefusedError("frame_refused", str(exc)) from exc
    except (ChargeAirOverrideError, ValueError) as exc:
        raise FeedRefusedError("bad_calibration", str(exc)) from exc
    return FeedOrder(
        setup=setup_text(frame, config.hardware.can.channel, adc),
        socket=feed.socket,
        can_id=frame.frame.id,
        source=feed.source,
        scale_status=status,
    )


def _adc_source(
    config: CanaryConfig, hat_adc: HatAdcConfig
) -> tuple[dict[str, object], dict[str, str]]:
    scale = current_scale(config)["scale"]
    lines = _adc_lines(
        load_hat_adc_board(hat_adc.board),
        load_charge_air_sensor(config),
        scale["slope_kpa_per_v"],
        scale["offset_kpa"],
    )
    return lines, {"pressure": scale["status"], "temperature": scale["temperature_status"]}


# -- the conversation with the program -----------------------------------------


class FeedLink:
    """One connection to ``canary-adc``'s feed. Closing it stops the feed."""

    def __init__(self, path: Path, setup: str) -> None:
        self._lock = threading.Lock()
        self._ended = False
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            self._sock.settimeout(_ANSWER_SECONDS)
            self._sock.connect(str(path))
            self.state = self._ask(f"setup\n{setup}")
        except BaseException:
            self._sock.close()
            raise

    def permit(self, seconds: float, baro: tuple[float, int] | None) -> None:
        """Allow sending for ``seconds`` more; ``baro`` is kPa and when it was
        read, in :func:`time.monotonic_ns`."""
        request = f"permit\nuntil {time.monotonic_ns() + round(seconds * 1e9)}"
        if baro is not None:
            request += f"\nbaro {baro[0]!r} {baro[1]}"
        self.state = self._ask(request)

    def hold(self) -> None:
        """Returns once no later frame can be sent."""
        self.state = self._ask("hold")

    def end(self) -> None:
        """Hold, and hang up. One step to a :meth:`permit` from another thread:
        it comes before the hold or is refused."""
        with self._lock:
            if self._ended:
                return
            self._ended = True
            try:
                self.state = self._exchange("hold")
            except (OSError, FeedRefusedError):
                # Gone already, or it is told by the hanging up.
                log.debug("the feed's program did not answer the last hold", exc_info=True)
            finally:
                self._sock.close()

    def _ask(self, request: str) -> dict[str, str]:
        with self._lock:
            if self._ended:
                raise FeedRefusedError("ended", "the feed was disarmed")
            return self._exchange(request)

    def _exchange(self, request: str) -> dict[str, str]:
        self._sock.sendall(request.encode())
        answer = self._sock.recv(_ANSWER_BYTES).decode()
        head, _, body = answer.partition("\n")
        if head != "ok":
            raise FeedRefusedError(
                "program_refused", head.removeprefix("refused ") or "canary-adc hung up"
            )
        return dict(line.split(" ", 1) for line in body.splitlines())


_FLAGS = ("in_flight", "id_in_use", "realtime")
_COUNTS = ("sent", "unconfirmed", "held_back", "missed", "refused", "lapses")


class _Armed:
    """The feed from one arming to its end."""

    def __init__(
        self,
        order: FeedOrder,
        baro: Callable[[], tuple[float, int] | None],
        replaying: Replaying,
        power: VehiclePower,
        ended: Callable[[_Armed, str], None],
    ) -> None:
        self.order = order
        self.at = datetime.now(UTC)
        #: Why nothing is being sent, ``None`` while it is.
        self.holding: str | None = "starting"
        self._baro = baro
        self._replaying = replaying
        self._power = power
        self._ended = ended
        self._stop = threading.Event()
        self.link = FeedLink(order.socket, order.setup)
        self._thread = threading.Thread(target=self._run, name="measurement-feed", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Ends it. No frame is handed over after this returns."""
        self._stop.set()
        self.link.end()
        if threading.current_thread() is not self._thread and self._thread.is_alive():
            self._thread.join(timeout=2 * _ANSWER_SECONDS)

    def _reason_to_hold(self) -> str | None:
        if tx_gate.passive_armed():
            return "passive"
        if tx_gate.is_passive():
            return f"ecm_session:{tx_gate.ecm_session_owner()}"
        if self._replaying():
            return "replay"
        silent = self._power.bus_silent_for()
        if silent is None or silent > QUIET_SECONDS:
            return "bus_quiet"
        return None

    def _run(self) -> None:
        asked_at = -math.inf
        try:
            while not self._stop.is_set():
                holding = self._reason_to_hold()
                now = time.monotonic()
                every = RENEW_SECONDS if holding is None else _IDLE_SECONDS
                if holding != self.holding or now - asked_at >= every:
                    if holding is None:
                        self.link.permit(PERMIT_SECONDS, self._baro())
                    else:
                        self.link.hold()
                    if holding != self.holding:
                        log.info("measurement feed %s", holding or "sending")
                    self.holding, asked_at = holding, now
                    if self.link.state.get("id_in_use") == "1":
                        self._ended(self, "id_in_use")
                        return
                    if self.link.state.get("running") == "0":
                        self._ended(self, "the sending thread ended")
                        return
                self._stop.wait(CHECK_SECONDS)
        except FeedRefusedError as exc:
            self._gone(exc.detail)
        except OSError as exc:
            self._gone(f"canary-adc went away: {exc}")
        except Exception as exc:
            log.exception("the measurement feed failed")
            self._gone(f"{type(exc).__name__}: {exc}")

    def _gone(self, reason: str) -> None:
        if not self._stop.is_set():
            self._ended(self, reason)

    def payload(self) -> dict[str, Any]:
        state = self.link.state
        return {
            "sending": self.holding is None,
            "holding": self.holding,
            "armed_at": self.at.isoformat(),
            "can_id": f"0x{self.order.can_id:03X}",
            "source": self.order.source,
            "scale_status": self.order.scale_status,
            **{name: state.get(name) == "1" for name in _FLAGS},
            **{name: int(state.get(name, 0)) for name in _COUNTS},
            "error": state.get("error") or None,
        }


class MeasurementFeed:
    """The one switch. Off when the process starts, and again when it ends."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._armed: _Armed | None = None
        self._last_end: str | None = None
        self._barometer: tuple[float, int] | None = None

    def note(self, record: TelemetryRecord) -> None:
        """Every record a collector puts on the daemon's queue, armed or not.
        Keeps the newest barometer reading: kPa, and when the ECM's answer
        arrived, in :func:`time.monotonic_ns`. An impossible value is no reading,
        and does not leave the one before it standing."""
        if record.channel != BARO_CHANNEL or record.source != OBD_SOURCE:
            return
        if REPLAY_SOURCE_AT_KEY in record.metadata:
            return
        now = time.time()
        acquired = record.metadata.get("acquired_at")
        at = record.timestamp.timestamp()
        if isinstance(acquired, int | float) and math.isfinite(acquired):
            at = acquired
        read_ns = time.monotonic_ns() - round(max(0.0, now - at) * 1e9)
        kpa = record.value
        if isinstance(kpa, int | float) and BARO_KPA[0] <= kpa <= BARO_KPA[1]:
            self._barometer = (float(kpa), read_ns)
        else:
            self._barometer = None

    def arm(
        self,
        order: FeedOrder,
        *,
        replaying: Replaying,
        power: VehiclePower = VEHICLE_POWER,
    ) -> None:
        """Start under ``order``. :class:`FeedRefusedError` when it cannot; one
        that is already armed is left as it is. ``replaying`` is asked again and
        again: it holds while that is true."""
        with self._lock:
            if self._armed is not None:
                raise FeedRefusedError("already_armed", "disarm it first")
            # Before the first frame can go out, so none is recorded.
            private_traffic.hold(OWNER, {order.can_id})
            try:
                armed = _Armed(order, lambda: self._barometer, replaying, power, self._ended)
            except FeedRefusedError:
                private_traffic.release(OWNER)
                raise
            except (OSError, ValueError) as exc:
                private_traffic.release(OWNER)
                raise FeedRefusedError(
                    "program_unavailable", f"canary-adc on {order.socket}: {exc}"
                ) from exc
            self._armed, self._last_end = armed, None
        log.warning(
            "measurement feed ARMED",
            extra={"can_id": f"0x{order.can_id:03X}", "feed_source": order.source},
        )
        armed.start()

    def disarm(self, reason: str) -> bool:
        """Stop, and stay off. Whether it was armed."""
        with self._lock:
            armed = self._armed
        return armed is not None and self._end(armed, reason)

    def _ended(self, armed: _Armed, reason: str) -> None:
        self._end(armed, reason)

    def _end(self, armed: _Armed, reason: str) -> bool:
        armed.stop()
        with self._lock:
            if self._armed is not armed:
                return False
            self._armed, self._last_end = None, reason
        private_traffic.release(OWNER)
        log.warning("measurement feed disarmed", extra={"reason": reason})
        return True

    def reset(self) -> None:
        """As the process started."""
        self.disarm("reset")
        with self._lock:
            self._last_end = self._barometer = None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            armed, last_end = self._armed, self._last_end
        if armed is None:
            return {"armed": False, "sending": False, "last_end": last_end}
        return {"armed": True, **armed.payload()}


#: The daemon's one feed.
MEASUREMENT_FEED = MeasurementFeed()


__all__ = [
    "BARO_CHANNEL",
    "CHECK_SECONDS",
    "MEASUREMENT_FEED",
    "OWNER",
    "PERMIT_SECONDS",
    "QUIET_SECONDS",
    "SETUP_VERSION",
    "FeedLink",
    "FeedOrder",
    "FeedRefusedError",
    "MeasurementFeed",
    "order_for",
    "setup_text",
]
