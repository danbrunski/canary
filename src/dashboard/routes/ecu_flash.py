"""The ECU flash control surface (W10 step C3).

Three routes, deliberately shaped so the operator is the only one who can
start a write:

* ``GET  /control/ecu/flash`` -- the current job state, and every precondition
  with its own verdict, so a refusal can be read before one is provoked.
* ``POST /control/ecu/flash`` -- start one flash. The body must restate the
  image sha256 and the ECU, and those fields are never defaulted or derived
  from the rest of the request: :mod:`src.control.nonvolatile_write` compares
  them against what the daemon itself resolved, so a caller that cannot read
  the file and the ECU label cannot produce them.
* ``GET  /control/ecu/flash/history`` -- the sidecars of past attempts.

There is no cancel route. A flash is interruptible only in the sense that
makes an ECU unrecoverable; the job's own refusals are the way to not flash.

**MCP mirrors these** (``start_ecu_flash``; operator decision, 2026-12-28),
through this route and nothing deeper. Called from there the agent supplies both
the request and its confirmations, so they are a transcription rather than a
person's check, and that tool therefore cannot ask for ``whole_image``.
``tests/test_nonvolatile_write.py`` pins both.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI, HTTPException
from pydantic import Field, model_validator
from starlette.concurrency import run_in_threadpool

from src.analysis.rom_map import ROM_MAP_FILE, RomMap
from src.collection import tuning_profile
from src.collection.kline.profile import load_kline_profile
from src.config import CanaryConfig
from src.control.calibration import append_flash
from src.control.ecu_flash_entry import load_entry_provider
from src.control.ecu_flash_job import (
    EcuFlashJob,
    FlashOperation,
    FlashRefusedError,
    flash_attempts,
)
from src.control.flash_wear import FlashWearLedger, FlashWearUnreadableError
from src.control.flashed_images import flashed_shas
from src.control.key_off_owed import KeyOffOwed
from src.control.nonvolatile_write import (
    SUPPLY_VOLTAGE_SOURCES,
    NonvolatileWriteSignals,
    supply_voltage_from_latest_rows,
    supply_voltage_sources,
)
from src.control.rom_flash_recipe import load_flash_recipe
from src.control.rom_library import RomLibrary
from src.daemon.ups import build_power_snapshot, read_keepalive_remaining, read_watchdog_status
from src.dashboard.app_context import AppContext, mount_router
from src.dashboard.readers import read_latest_per_channel, read_vehicle_reading
from src.dashboard.routes.rom_library import capture_activity
from src.dashboard.status import derive_vehicle_state_from_storage
from src.decode.dids import load_repo_did_map
from src.decode.engineering import physical_value
from src.strict_model import StrictModel
from src.timefmt import utc_datetime
from src.vehicle.platforms import vehicle_data_file
from src.vehicle.profiles import active_registry
from src.vehicle.profiles import profile_dir as vehicle_profile_dir
from src.vehicle.tune_revisions import (
    RegistryConflictError,
    TuneRevision,
    TuneRevisionRegistry,
)
from src.vehicle_state import derive_from_live_source, running_replay_id

log = logging.getLogger(__name__)

#: Routes that start a non-volatile write. Named here so the guardrail test can
#: assert the set is exactly this, rather than merely non-empty.
FLASH_MUTATION_ROUTES: tuple[str, ...] = ("/control/ecu/flash",)


class EcuFlashRequest(StrictModel):
    """One flash, as the operator states it.

    ``confirm_image_sha256`` and ``confirm_ecu`` have no defaults on purpose.
    They are the operator restating, from the file and the ECU label in front
    of them, what they mean to write and where. Give them a default, or derive
    them from ``image_sha256``, and the confirmation becomes this code agreeing
    with itself.
    """

    image_sha256: str = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")
    confirm_image_sha256: str = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")
    confirm_ecu: str = Field(min_length=1)
    #: Which operation this is. ``active_calibration`` writes whichever region
    #: the ECM currently reads; ``whole_image`` makes the module's flash equal
    #: the image and writes erase sectors the other cannot reach; ``repair``
    #: finishes a write an earlier run left unverified.
    #:
    #: This one *does* default, where the confirmations above must not: the
    #: default is the operation that cannot change which program runs, and an
    #: image built for the other layout is refused by the plan either way. The
    #: write that needs naming is the other one, and it is named twice.
    operation: FlashOperation = "active_calibration"
    #: Required to equal ``operation`` for ``whole_image`` and ``repair``: the
    #: operator naming a program write twice, as they already name the image
    #: twice.
    confirm_operation: FlashOperation | None = None
    #: The operator stating that the vehicle is stationary with the key on.
    #: Only a repair accepts it, and only while the module cannot answer OBD --
    #: a module in the flash kernel reports no rpm and no speed, so the usual
    #: engine-off check refuses every repair and would leave the module
    #: half-written for good. Required for a repair, refused for anything else;
    #: :mod:`src.control.nonvolatile_write` enforces both, so a caller cannot
    #: spend attested evidence on an ordinary write.
    stationary_attested_by: str = ""
    #: What the tune history calls this flash once the write has verified. Omitted,
    #: it takes the image's name in the ROM library.
    revision: str | None = None
    notes: str = ""
    #: Do everything up to the first erase, then restart the ECM: nothing is
    #: written. The same request with this unset is the flash it rehearsed.
    rehearsal: bool = False

    @model_validator(mode="after")
    def _confirm_a_program_write(self) -> EcuFlashRequest:
        if self.operation in ("whole_image", "repair") and (
            self.confirm_operation != self.operation
        ):
            raise ValueError(
                f"a {self.operation} flash writes erase sectors a calibration flash cannot "
                f"reach, so confirm_operation must also be {self.operation!r}"
            )
        if self.operation == "repair" and not self.stationary_attested_by.strip():
            raise ValueError(
                "a repair needs stationary_attested_by: the module being repaired cannot answer "
                "OBD, so nothing measures whether the vehicle is stationary and the operator has "
                "to state it"
            )
        if self.operation != "repair" and self.stationary_attested_by.strip():
            raise ValueError(
                "stationary_attested_by is only accepted by a repair; an ordinary write needs "
                "the module to answer OBD and show the vehicle is stationary"
            )
        return self


def _library_name(library: RomLibrary, image_sha256: str) -> str:
    try:
        entry = library.entry(image_sha256)
    except (KeyError, OSError, ValueError):
        return image_sha256[:12]
    named = entry.get("label") or Path(entry.get("filename") or "").stem
    return str(named or image_sha256[:12])


def _record(config: CanaryConfig, library: RomLibrary, revision: TuneRevision) -> str:
    """Append the revision with the fingerprint the ECU will now report, so a later
    flash nobody recorded is noticed. The record never fails for want of one.

    Returns the name it went in under. The history holds each name once, and a tune can be
    flashed again: the second time gets its date too, because a flash left out of the history
    has every later log credited to the tune it replaced.
    """
    registry = active_registry(config)
    if registry is not None and any(r.revision == revision.revision for r in registry.revisions):
        dated = f"{revision.revision} ({revision.flashed_at:%Y-%m-%d %H:%M:%S})"
        revision = revision.model_copy(update={"revision": dated})
    did_map = load_repo_did_map()
    access = None if did_map is None or did_map.access is None else did_map.access.calibration_id
    if access is not None and access.fingerprint is not None and revision.image_sha256:
        try:
            fingerprint = access.fingerprint.of(library.image(revision.image_sha256))
            revision = revision.model_copy(update={"fingerprint": fingerprint})
        except (KeyError, OSError, ValueError):
            log.warning("flash recorded without a fingerprint", exc_info=True)
    append_flash(config, revision)
    return revision.revision


#: Where road speed is read from, freshest wins. The broadcast channel updates
#: far faster than the Mode 01 PID, but either answers "is it stationary"; an
#: absent reading is not treated as zero, because the gate refuses an unknown
#: speed and must keep doing so.
SPEED_CHANNELS: tuple[tuple[str, str], ...] = (
    ("decoded", "VEHICLE_SPEED_2D1"),
    ("obd", "SPEED"),
)


def _speed_from_rows(
    rows: list[dict[str, Any]], *, now: datetime
) -> tuple[float | None, float | None]:
    """Road speed and its age from latest-per-channel rows, or ``(None, None)``."""
    best: tuple[float, float] | None = None
    for row in rows:
        key = (str(row.get("source")), str(row.get("channel")))
        if key not in SPEED_CHANNELS:
            continue
        value = row.get("value")
        if not isinstance(value, int | float) or isinstance(value, bool):
            continue
        # A ``decoded:`` row holds raw counts; ``None`` is a sentinel word.
        speed = physical_value(float(value), f"{key[0]}:{key[1]}")
        raw = row.get("timestamp")
        if raw is None or speed is None:
            continue
        try:
            stamp = utc_datetime(raw)
        except (TypeError, ValueError):
            continue
        age = (now - stamp).total_seconds()
        if age < 0:  # a clock fault, not a fresh reading
            continue
        if best is None or age < best[1]:
            best = (speed, age)
    return (None, None) if best is None else best


def _gated_rows(config: CanaryConfig, live_source: Any) -> list[dict[str, Any]]:
    """The newest reading of each channel the gate reads, as latest-value rows.

    From the daemon's memory whenever it has one. The Parquet files are flushed
    every 5 s, which is also the gate's age limit, so read from disk the 10 Hz
    12 V sense was over it 2 % of the time and road speed 7-61 % (three sessions,
    2026-12-29). Between blocks, each of those would have stopped a flash
    half-written.
    """
    if live_source is None:
        return read_latest_per_channel(config.collection.storage_path)
    rows: list[dict[str, Any]] = []
    for source, channel in (*SPEED_CHANNELS, *SUPPLY_VOLTAGE_SOURCES):
        seen = live_source.latest_observation(f"{source}:{channel}")
        if seen is not None:
            value, observed_at = seen
            rows.append(
                {"source": source, "channel": channel, "value": value, "timestamp": observed_at}
            )
    return rows


def read_flash_signals(config: CanaryConfig, ctx: AppContext) -> NonvolatileWriteSignals:
    """The live conditions :mod:`src.control.nonvolatile_write` gates a write on.

    Everything here is read fresh at the moment the authorization is requested
    -- the guard re-checks the ages itself, and re-checks between blocks, so a
    cached snapshot would be the one thing that could let a flash start on stale
    evidence that the engine is off.

    Speed and supply voltage come from :func:`_gated_rows`. Without a live
    source it reads the *live* session directory, which is what
    ``read_latest_per_channel`` resolves: during a capture the previous
    session's rows would read as current, and a stale 12.6 V is precisely the
    reading this gate must not accept.
    """
    now = datetime.now(UTC)
    if ctx.live_source is not None:
        state = derive_from_live_source(
            ctx.live_source, replay_controller=ctx.replay_controller, now=now
        )
    else:
        state = derive_vehicle_state_from_storage(
            config.collection.storage_path, replay_controller=ctx.replay_controller
        )
    try:
        rows = _gated_rows(config, ctx.live_source)
    except Exception:  # noqa: BLE001 - an unreadable session is an unknown voltage
        rows = []
    voltage = supply_voltage_from_latest_rows(
        rows,
        now=now,
        max_age_seconds=config.nonvolatile_write.max_signal_age_seconds,
        sources=supply_voltage_sources(config.hardware),
    )
    power = build_power_snapshot(
        read_watchdog_status(ctx.ups_status_path), read_keepalive_remaining()
    )
    soc = power.get("soc")
    speed, speed_age = _speed_from_rows(rows, now=now)
    return NonvolatileWriteSignals(
        vehicle_state=state,
        vehicle_speed_kph=speed,
        vehicle_speed_freshness_seconds=speed_age,
        battery_voltage=voltage,
        ups_soc_percent=float(soc) if isinstance(soc, int | float) else None,
    )


def build_flash_job(app: FastAPI, ctx: AppContext) -> EcuFlashJob | None:
    """Build the flash job, or ``None`` if this install cannot flash.

    Returns ``None`` for the two routine cases -- no kernel configured, and no
    bootloader-entry provider configured -- and lets
    :class:`~src.control.ecu_flash_entry.EntryProviderError` out for the third:
    a provider that *is* named but will not load. Swallowing that one would
    report "this install cannot flash" for what is actually a typo in the single
    field that decides whether flashing is possible.
    """
    config: CanaryConfig = ctx.config
    flash = config.ecu_flash
    if not flash.can_enter:
        return None
    bring_up = load_entry_provider(flash, config)
    if bring_up is None:  # pragma: no cover - can_enter already required it
        return None

    library: RomLibrary = app.state.rom_library

    profile = vehicle_profile_dir(config)

    def recipe() -> Any:
        found = vehicle_data_file(
            profile,
            "rom_flash.yaml",
            make=config.vehicle.make,
            model=config.vehicle.model,
            year=config.vehicle.year,
        )
        return load_flash_recipe(found.path, None)

    wear = FlashWearLedger(
        config.daemon.flash_jobs_dir / "erase_cycles.json", budget=flash.erase_cycle_budget
    )
    # Seed the pre-ledger count from the tune history: flashes made before this
    # ledger existed still spent cycles. A lower bound, and the ledger says so.
    # Revisions this job recorded are left out: the ledger saw those erases.
    registry: TuneRevisionRegistry | None = None
    try:
        registry = active_registry(config)
    except (RegistryConflictError, OSError, ValueError, yaml.YAMLError) as exc:
        # /status carries this as a calibration alert. Raising here stopped the whole
        # daemon on 2027-01-01; the next start with a readable history seeds the count.
        log.error("flash wear not counted from the tune history: %s", exc)
    try:
        noted = wear.noted_revisions()
    except FlashWearUnreadableError as exc:
        # The job's ``flash_wear`` precondition refuses every flash with this
        # reason. Raising here would take the whole dashboard down instead.
        log.error("%s", exc)
        registry = None
        noted = frozenset()
    recorded = (
        0
        if registry is None
        else sum(1 for item in registry.revisions if item.revision not in noted)
    )
    if recorded:
        # Every recorded flash erased the sectors this platform's recipe names,
        # whatever bytes it changed -- the map slots and the block holding the
        # checksum words, which move every time. The recipe says which; nothing
        # here hard-codes them.
        try:
            sectors = sorted(recipe().wear.erase_sectors)
        except (OSError, ValueError) as exc:
            # The job's ``recipe`` precondition refuses every flash with this
            # reason. Raising here would take the whole dashboard down instead.
            log.warning("no usable flash recipe for this vehicle: %s", exc)
        else:
            wear.seed_from_revisions(sectors=sectors, flashes=recorded)

    audit = ctx.audit_logger
    if audit is None:
        return None

    def live_calibration_id() -> str | None:
        reported = tuning_profile.calibration_snapshot()["ecu_calibration_id"]
        return None if reported is None else str(reported)

    def rom_map_for_the_module() -> RomMap:
        """The map that describes the ECU *on the bus*, not the active profile's.

        Those are the same thing on the truck, and only on the truck. The bench
        ECM is its own profile (its own VIN), and a module converted between
        programs reports a different calibration before and after -- so the map
        has to follow what the module says it is, or the flash that put a
        program on it cannot take it back off.

        When no map names the reported calibration this falls back to the
        active profile's, carrying no claim that it fits: the job's own
        calibration check then refuses and says the ECU needs its own map. One
        refusal, in one place.
        """
        match = library.map_for_calibration(live_calibration_id())
        if match.rom_map is None:
            raise FileNotFoundError(
                f"no vehicle profile on this install has a {ROM_MAP_FILE}, so there is nothing "
                "to flash through"
            )
        return match.rom_map

    def rom_map_for_image(image: bytes) -> RomMap | None:
        """The map naming the image's own calibration, or ``None``."""
        match = library.map_for(image)
        return match.rom_map if match.reason is None else None

    key_off: KeyOffOwed | None = app.state.key_off_owed
    return EcuFlashJob(
        recipe=recipe,
        rom_map=rom_map_for_the_module,
        kline_profile=lambda: load_kline_profile(config.daemon.kline_profile),
        map_for_image=rom_map_for_image,
        image_for=library.image,
        backup_for=lambda ecu, writing: library.backup_for(
            ecu,
            writing,
            held=[sha for _, sha in flashed_shas(library, config.daemon.flash_jobs_dir)],
        ),
        eeprom_copy=lambda: app.state.eeprom_job.has_copy(),
        store_image=lambda data: str(
            library.add_image(data, source="ecu_read", label="pre-flash return image")[0]["sha256"]
        ),
        flash_config=flash,
        policy=config.nonvolatile_write,
        audit=audit,
        bring_up=bring_up,
        signals=lambda: read_flash_signals(config, ctx),
        vehicle=lambda: read_vehicle_reading(
            config, live_source=ctx.live_source, replay_controller=ctx.replay_controller
        ),
        capture_active=lambda: capture_activity(ctx.capture_controller),
        ecu_calibration_id=live_calibration_id,
        forget_calibration=tuning_profile.forget_ecu_calibration_id,
        sidecar_dir=config.daemon.flash_jobs_dir,
        wear=wear,
        record_revision=lambda revision: _record(config, library, revision),
        image_name=lambda sha: _library_name(library, sha),
        publish=ctx.publish_control_event,
        ecm_restarted=lambda at: None if key_off is None else key_off.mark(at),
    )


def flash_unavailable_reason(config: CanaryConfig, job: EcuFlashJob | None) -> str | None:
    """Why this install cannot flash at all, or ``None`` if it can."""
    if job is not None:
        return None
    if not config.ecu_flash.available:
        return (
            "config.ecu_flash names no RAM kernel, so this install cannot flash. Set "
            "ecu_flash.kernel_path and ecu_flash.kernel_sha256."
        )
    return (
        "no kernel-entry provider is wired on this install. Entering the bootloader and "
        "uploading the RAM kernel needs the kernel's own encryption and the ECU's "
        "SecurityAccess keyset, and neither is in this repository (the kernel is GPL and "
        "travels out of band; the keyset is not published). src.control.ecu_flash.upload_kernel "
        "takes both as arguments for exactly this reason."
    )


def register_ecu_flash_routes(app: FastAPI, ctx: AppContext) -> None:
    """Register the flash routes.

    The job comes from ``app.state.ecu_flash_job`` when something set it before
    registration (the same way the ROM editor's routes take their images from
    ``app.state.rom_library``), and is ``None`` otherwise. The routes exist
    either way, because "this install cannot flash, and here is why" is a better
    answer than a 404 that reads as a missing feature -- and the reason differs:
    an unconfigured kernel is one thing to fix, a missing bootloader-entry
    provider another.
    """
    config: CanaryConfig = ctx.config
    router = ctx.router()
    key_off: KeyOffOwed | None = None
    if ctx.live_source is not None:
        key_off = KeyOffOwed(
            config.daemon.flash_jobs_dir,
            ecm_heard=lambda: ctx.live_source.ecm_heard,
            replaying=lambda: running_replay_id(ctx.replay_controller) is not None,
        )
    app.state.key_off_owed = key_off
    job: EcuFlashJob | None = getattr(app.state, "ecu_flash_job", None)
    if job is None:
        job = build_flash_job(app, ctx)
    app.state.ecu_flash_job = job

    def _unavailable() -> dict[str, Any]:
        return {
            "status": "unavailable",
            "detail": flash_unavailable_reason(config, job) or "",
            "preconditions": [],
            "warnings": [],
        }

    @router.get("/control/ecu/flash")
    async def get_ecu_flash() -> dict[str, Any]:
        if job is None:
            return _unavailable()
        state: dict[str, Any] = await run_in_threadpool(job.state)
        checks = await run_in_threadpool(job.preconditions)
        backup = await run_in_threadpool(job.backup)
        return {
            **state,
            "preconditions": checks,
            # What a flash started now would warn about; the warnings a past run
            # started with are in its history entry.
            "backup": backup,
            "eeprom_copy": await run_in_threadpool(job.eeprom_copy),
            "warnings": await run_in_threadpool(job.warnings, backup),
            "transport": config.ecu_flash.transport,
            "repair_owed": await run_in_threadpool(job.repair_owed),
            "key_off_owed": None if key_off is None else key_off.owed(),
        }

    @router.post("/control/ecu/flash", status_code=202)
    async def post_ecu_flash(request: EcuFlashRequest) -> dict[str, Any]:
        """Start one flash. 409 names every precondition that refused it.

        ``warnings`` in the reply did not refuse it: no backup of this ECU in the
        ROM library, or no copy of its EEPROM.
        """
        if job is None:
            raise HTTPException(409, _unavailable()["detail"])
        try:
            result: dict[str, Any] = await run_in_threadpool(
                lambda: job.start(
                    image_sha256=request.image_sha256,
                    operator_confirmed_image_sha256=request.confirm_image_sha256,
                    operator_confirmed_ecu=request.confirm_ecu,
                    operation=request.operation,
                    stationary_attested_by=request.stationary_attested_by,
                    revision=request.revision,
                    notes=request.notes,
                    rehearsal=request.rehearsal,
                )
            )
        except FlashRefusedError as exc:
            raise HTTPException(409, str(exc)) from exc
        return result

    @router.get("/control/ecu/flash/history")
    async def get_ecu_flash_history() -> dict[str, Any]:
        return {"attempts": flash_attempts(config.daemon.flash_jobs_dir)}

    mount_router(app, router)


__all__ = [
    "FLASH_MUTATION_ROUTES",
    "EcuFlashRequest",
    "flash_unavailable_reason",
    "register_ecu_flash_routes",
]
