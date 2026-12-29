"""The small independent sections: trends, notifications, online training,
non-volatile write interlocks, tuning readiness, profiles, auto-tagging,
LLM assist, plausibility, committees and the live twin (R21).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from src.paths import ANALYSES_DIR, CONTROL_DIR
from src.strict_model import StrictModel

_log = logging.getLogger(__name__)


class CompanionConfig(StrictModel):
    """Companion mode: this daemon keeps a library synced from a CANary Pi.

    A laptop runs the whole daemon with no bus (``scripts/canary_desk.py``)
    and, with this on, also acts as the companion of a Pi on the network:
    sessions are pulled into the library, models are published back, and
    the ``/companion/*`` routes (``src.dashboard.routes.companion_link``)
    are served beside the dashboard. The library's ``sessions/`` becomes
    ``collection.storage_path``, so the Sessions panel lists what was synced.
    Off by default: a Pi in the truck is nobody's companion.
    """

    enabled: bool = False
    #: Where the library lives. Unset: ``<daemon.state_dir>/library`` (S03),
    #: or ``~/.canary/library`` with no state dir. ``~`` is expanded.
    library_root: Path | None = None
    #: The Pi to link to, as a host or base URL. Unset: the one found on the
    #: network (``discover``), or the one chosen in the dashboard, which is
    #: remembered in the library (``pi.json``) and wins over this value.
    pi_host: str | None = None
    #: The environment variable holding the Pi's control token, when set.
    pi_token_env: str = "CANARY_CONTROL_TOKEN"
    #: Search the network for a Pi at startup when none is configured or
    #: remembered; exactly one found is linked, more are listed for a choice.
    discover: bool = True
    #: Whether the search sweeps every address of each attached network
    #: (254 connects on a home LAN), beyond the conventional names and the
    #: wired address. Off, only those are tried.
    discover_sweep: bool = True


class TrendsConfig(StrictModel):
    """Task 4.4 trend-test parameters (``src.analysis.trends``). All defaulted
    to the textbook values so configs predating this task keep loading."""

    #: Tabular-CUSUM slack ``k``, in reference-std units — half the shift
    #: size worth detecting.
    cusum_k: float = Field(default=0.5, ge=0.0)
    #: Tabular-CUSUM decision interval ``h``, in reference-std units — the
    #: alarm threshold. 4-5 sigma is the usual textbook range.
    cusum_h: float = Field(default=5.0, gt=0.0)
    #: Mann-Kendall two-tailed significance level.
    mann_kendall_alpha: float = Field(default=0.05, gt=0.0, lt=1.0)


class NotificationsConfig(StrictModel):
    """Push notifications via ntfy (Phase 5, eval-longitudinal-and-dtc.md).

    Ships disabled with no real topic baked in (operator-approved decision,
    see OVERNIGHT-QUEUE.md Q12) — a made-up ``topic`` would either silently
    no-op against ntfy.sh or, worse, land on a stranger's public topic.
    Turning this on for the operator's actual ntfy instance is an explicit
    morning task, not something to flip during unattended work. All fields
    default so configs predating this section keep loading with
    notifications off.
    """

    enabled: bool = False
    #: Base ntfy server URL (self-hosted or the public ``ntfy.sh``).
    ntfy_url: str = "https://ntfy.sh"
    #: ntfy topic to POST to. Blank until the operator picks a real one.
    topic: str = ""
    #: Minimum ``AnomalyEvent.score`` (same larger-is-worse scale each source
    #: already uses) that reaches a push (5.3's critical-alert hook).
    min_severity: float = Field(default=0.8, ge=0.0)
    #: Hard cap on pushes per recording session — a flapping detector must
    #: never turn into a phone full of notifications.
    max_pushes_per_session: int = Field(default=3, ge=0)
    #: End-of-drive digest push (5.5) — independent toggle from the
    #: per-event critical-alert hook above.
    digest_enabled: bool = False


class OnlineTrainingConfig(StrictModel):
    """Config-gated scheduled retrain (Task 3.2, online-training-strategy.md).

    **Ships disabled** — a hard pre-made decision (queue Round-2): enabling
    unattended scheduled retrains against the real corpus is an explicit
    operator action, never an unattended default. When enabled, the daemon's
    ``run_online_training_scheduler`` background task (mirrors
    ``run_retention_sweeper``'s asyncio-task-on-a-cadence shape) submits a
    ``retrain_all`` job through the existing ``JobController`` every
    ``interval_seconds`` — the same subprocess-isolated mechanism the
    dashboard's manual "Retrain" button already uses, so a scheduled retrain
    never runs on the daemon's own event loop or blocks real-time capture.
    The job is windowed to the trailing ``window_days`` of sessions
    (``--since``, Task 3.1) — a genuine sliding window, not a fixed corpus —
    and the scheduler never adds ``--no-calibration-holdout``: a window too
    small to spare a calibration holdout is refused by ``retrain.py`` itself
    (Task 3.1) and logged as a skip, never degraded to in-sample calibration.
    """

    enabled: bool = False
    #: Seconds between scheduled-retrain attempts.
    interval_seconds: float = Field(default=86400.0, gt=0.0)
    #: Rolling-window length in days passed to ``retrain.py --since``.
    window_days: int = Field(default=30, gt=0)
    #: How often the scheduler re-checks a submitted job's status while
    #: waiting for it to finish (a cheap in-memory dict lookup — this is not
    #: additional training, just how promptly the loop notices completion).
    poll_interval_seconds: float = Field(default=5.0, gt=0.0)


class NonvolatileWriteConfig(StrictModel):
    """Interlocks for the ECU-programming path (W07, W10).

    These defaults intentionally refuse uncertain or marginal supply/state
    conditions. Consumed by the mandatory authorization gate every programming
    transport goes through.
    """

    authorization_ttl_seconds: float = Field(default=120.0, gt=0.0, le=600.0)
    max_signal_age_seconds: float = Field(default=5.0, gt=0.0, le=10.0)
    stationary_speed_max_kph: float = Field(default=0.5, ge=0.0, le=2.0)
    #: Checked before the first erase and again before every block. The ECM's own
    #: firmware refuses SecurityAccess below 10.48 V (raw 0x83 of the byte behind
    #: DID 0x1103, 0.08 V per count); this keeps 1.0 V above it. It was 12.0,
    #: inside the normal range: a healthy truck with the key on and the engine
    #: off read below that in 11 of 19 stored sessions, and below 11.5 in one
    #: (operator, 2026-12-29). A floor set too high is not the safe direction,
    #: because between blocks a refusal is what leaves the ECU half-written.
    min_battery_voltage: float = Field(default=11.5, gt=0.0)
    #: How old the last full look at the vehicle may be when a flash asks for
    #: permission. It is taken just before the RAM kernel replaces the ECM's
    #: program, because nothing answers OBD afterwards. The longest honest
    #: wait is a whole-image flash over K-line: ~6.5 min of upload and reads.
    max_pre_entry_age_seconds: float = Field(default=600.0, gt=0.0, le=1800.0)

    @model_validator(mode="before")
    @classmethod
    def _retired_ups_rules(cls, data: Any) -> Any:
        """The two UPS rules are retired (operator, 2026-12-29).

        ``ups_runtime_margin_seconds`` judged an estimate nothing ever produced,
        and ``min_ups_soc_percent`` a charge the truck's power board does not
        report. Both watched the Pi's supply, not the ECM's. The example config
        shipped the keys, so a config that still sets them loads, and says so.
        """
        retired = ("min_ups_soc_percent", "ups_runtime_margin_seconds")
        if not isinstance(data, dict) or not any(key in data for key in retired):
            return data
        for key in retired:
            if key in data:
                _log.warning(
                    "nonvolatile_write.%s is retired and ignored: the UPS no longer decides "
                    "whether an ECU write may run. Delete the key from this config.",
                    key,
                )
        return {key: value for key, value in data.items() if key not in retired}


class EcuFlashConfig(StrictModel):
    """The out-of-band RAM flash kernel, and which bus the flasher talks it over.

    The stock ECU exposes no standard-UDS programming path for the calibration
    blocks, so :mod:`src.control.ecu_flash` uploads a small kernel to RAM. That
    binary is **not** in Git (it is GPLv3, and it is not ours to ship): it is
    copied to the Pi out of band, and this is where the operator names it and
    pins its sha256. The flasher verifies the file against ``kernel_sha256``
    before upload and refuses on any difference, so a swapped or truncated
    kernel cannot be run on an ECU.

    Unset (the default) means this vehicle cannot be flashed by CANary at all,
    which is the right default for every install that has not deliberately set
    it up. The interlocks that decide whether a write may *start* are
    ``nonvolatile_write``, not this.
    """

    #: Absolute path to the kernel binary on the Pi, or ``None``: no flashing.
    kernel_path: Path | None = None
    #: Its expected sha256, lower-case hex. Required with ``kernel_path``.
    kernel_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    #: Which bus carries the conversation with the *running* kernel. The entry
    #: (SecurityAccess + upload) is always K-line. Must be one the vehicle's
    #: ``rom_flash.yaml`` allows, and must match the kernel build named above:
    #: the CAN build is a different binary with a different sha.
    transport: Literal["kline", "can"] = "kline"
    #: Dotted path to the out-of-tree callable that enters the bootloader and
    #: uploads the kernel, e.g. ``canary_rw.entry:build``. Entry needs two
    #: things this repository does not contain and will not: the kernel's own
    #: encryption (it is GPLv3 and not ours to ship) and the ECU's
    #: SecurityAccess keyset (not published).
    #: :func:`src.control.ecu_flash.upload_kernel` takes both as arguments for
    #: exactly this reason, and this names what supplies them.
    #:
    #: The callable is imported at daemon start and must accept the config and
    #: return ``(transport_name, kernel_bytes) -> KernelLink``. Unset means the
    #: routes answer "no entry provider" instead of 404 -- a different thing to
    #: fix than an unconfigured kernel.
    #:
    #: This imports operator-named code into the daemon. That is the operator's
    #: own rig and their own module; it is not a path anything untrusted
    #: reaches, and the alternative (vendoring a GPL binary and a published
    #: keyset) is worse.
    entry_provider: str | None = None
    #: Refuse a flash once a sector has been erased this many times. The flash
    #: is rated ~100 erase/write cycles per sector and a worn sector is
    #: terminal -- boot-mode recovery writes the same silicon. ``None`` keeps
    #: the ledger without ever refusing.
    erase_cycle_budget: int | None = Field(default=100, ge=1)

    @model_validator(mode="after")
    def _paired(self) -> EcuFlashConfig:
        if (self.kernel_path is None) != (self.kernel_sha256 is None):
            raise ValueError(
                "kernel_path and kernel_sha256 go together: a kernel with no pinned sha256 "
                "could not be verified before being run on an ECU, and a sha256 with no path "
                "names nothing"
            )
        if self.entry_provider is not None and self.kernel_path is None:
            raise ValueError(
                "entry_provider names something to upload a kernel with, but no kernel_path "
                "names the kernel it would upload"
            )
        if self.entry_provider is not None and ":" not in self.entry_provider:
            raise ValueError(
                f"entry_provider must be 'module.path:callable', not {self.entry_provider!r}"
            )
        return self

    @property
    def available(self) -> bool:
        """Whether a kernel is configured at all."""
        return self.kernel_path is not None

    @property
    def can_enter(self) -> bool:
        """Whether this install can actually bring a kernel up on an ECU."""
        return self.available and self.entry_provider is not None


class TuningReadinessConfig(StrictModel):
    """Floors for the ``/status.tuning_readiness`` chips (W02.4).

    Status only: nothing refuses an action on these.
    """

    min_ups_soc_percent: float = Field(default=40.0, ge=0.0, le=100.0)


class ProfilesConfig(StrictModel):
    """Multi-vehicle profile resolution (see ``src/vehicle/profiles.py``).

    When the Pi is plugged into a vehicle, the daemon reads the VIN
    (OBD-II Mode 09 PID 0x02) at startup and resolves it to a profile slug,
    then scopes every vehicle-specific path under ``<base>/<slug>/`` so two
    vehicles never share a training corpus or model set. All fields default so
    configs predating profiles keep loading; with the probe disabled or no VIN
    available the ``vehicle:`` block is used as the fallback/default profile.
    """

    enabled: bool = True
    #: VIN → profile registry (a daemon-managed *data* file, not canary.yaml).
    #: Not scoped per vehicle — it is the index that maps VIN to slug.
    registry_path: Path = Path("profiles.yaml")
    #: What this machine learned about its vehicles (display names, VINs seen,
    #: calibration ID / CVN), merged over ``registry_path`` by slug (S03.2).
    #: The tracked registry holds the laptop-authored vehicle parameters and is
    #: never written at runtime. Under ``daemon.state_dir`` when that is set.
    registry_overlay_path: Path = CONTROL_DIR / "profiles.yaml"
    #: Persist a freshly-seen VIN to the registry automatically (with a blank
    #: display name for the operator to fill in via the dashboard).
    auto_register: bool = True
    #: How long the startup VIN probe waits for the ECU's Mode 09 response.
    vin_probe_timeout_seconds: float = 2.0


class AutoTagConfig(StrictModel):
    """Thresholds for the motion-aware auto-tagger (Phase 2a.5/2a.6,
    docs/roadmap/archive/imu-gps-integration.md). One taxonomy, one config block:
    both the offline pass (``scripts/autotag.py``) and the live daemon hook
    evaluate the exact same thresholds, so tuning them (as real drives
    accumulate) never needs a redeploy — same philosophy as the behavior
    models' deviation bands.

    ``live_enabled`` is a **hard pre-made decision** (Round-2
    OVERNIGHT-QUEUE): ships ``False`` until Phase 2b hardware validation,
    independent of whether the offline pass is useful today (it is, for the
    GPS-only ``stopped``/``highway_cruise`` tags against existing sessions).
    """

    live_enabled: bool = False
    #: g — decimated ``imu:ACCEL_LON_MAX`` threshold, disambiguated into
    #: accel vs. brake by ``d(obd:SPEED)/dt``'s sign (IMU + OBD, no GPS).
    hard_accel_g: float = 0.35
    hard_brake_g: float = 0.40
    #: g — decimated ``imu:ACCEL_LAT_MAX`` threshold for ``cornering``.
    cornering_g: float = 0.30
    #: km/h — a launch's starting speed must be at/below this ("near-stop").
    launch_speed_max_kph: float = 5.0
    #: seconds a qualifying hard_accel must sustain from near-stop to count
    #: as ``launch`` rather than an ordinary hard_accel.
    launch_sustain_seconds: float = 1.5
    #: km/h — ``gps:speed`` at/below this counts as ``stopped`` (GPS-only,
    #: bus-independent — works even with no OBD/CAN fix at all).
    stopped_speed_max_kph: float = 3.0
    #: km/h — ``gps:speed`` at/above this, sustained, is a highway_cruise
    #: candidate.
    highway_speed_min_kph: float = 90.0
    #: seconds ``gps:speed`` must hold >= ``highway_speed_min_kph`` before
    #: ``highway_cruise`` tags.
    highway_sustain_seconds: float = 20.0
    #: g² — max variance of lon/lat accel allowed during the sustained-speed
    #: window (keeps a fast, bumpy/swervy stretch from reading as "cruise").
    #: Only applied when IMU accel columns are present; ignored otherwise.
    highway_max_accel_variance_g2: float = 0.02


class LLMAssistConfig(StrictModel):
    """Feature flag for the optional LLM-assist tier (Task S.4,
    docs/roadmap/llm-assist-and-compute-roadmap.md). Default ``False``: no
    producer exists yet (the roadmap's Sequencing step 1 is seams-only), and
    nothing on the capture path reads this block — it's read only by the
    dashboard's read-only analysis routes deciding whether to surface
    ``src.analysis.llm_assist`` cards or the disabled/absent state.
    """

    enabled: bool = False
    #: Where a future producer appends cards and the dashboard endpoint
    #: reads them from (``src.analysis.llm_assist.store.LlmAssistCardStore``).
    cards_path: Path = ANALYSES_DIR / "llm_assist_cards.jsonl"


class PlausibilityConfig(StrictModel):
    """Deterministic plausibility checks in the live tick (A05.9).

    Off by default: the per-tick cost has not been measured on the Pi
    against the missed-tick budget yet. When on, the vehicle's
    ``plausibility.yaml`` (profile data directory) is required — without it
    the evaluator is withheld and ``/status`` says why, rather than running on
    guessed tier intervals and confirmation policy. Detections are evidence
    records in ``<anomalies_dir>/plausibility-evidence.jsonl`` (replays:
    ``<anomalies_dir>/_replay/<id>.plausibility-evidence.jsonl``).
    """

    enabled: bool = False


class CommitteesConfig(StrictModel):
    """Sensor committees in the live tick (H04.2).

    On by default: with no ``committees.yaml`` in the profile data directory
    every committee reports ``not_configured`` and nothing flags, so the file
    — not this switch — is what arms a vehicle. ``enabled: false`` removes the
    evaluator entirely and ``/status`` says so.
    """

    enabled: bool = True


class TwinLiveConfig(StrictModel):
    """The target-phi twin on the live tick (E04.1).

    Off by default: E04.3 measures its per-tick cost on the Pi against the
    missed-tick and record-loss budget before live enablement. When on, the
    vehicle's ``target_phi_twin.yaml`` is required -- without it ``/status``
    says ``not_declared``. It never alerts and writes nothing.
    """

    enabled: bool = False
