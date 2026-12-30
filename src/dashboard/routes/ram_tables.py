"""The ECM's RAM tables over HTTP: read, preview, change (W11.C, W12.C).

A change is volatile. Nothing here reaches flash, and a restart of the ECM loads
the flashed table again, so none of this needs the flash routes' permission. It
does need the vehicle parked, which is checked before every request sent.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import Field

from src.analysis.canary_program import CanaryProgram
from src.analysis.ecm_receiver import receiver_config, receiver_layout
from src.analysis.ram_tables import (
    RAM_TABLES_FILE,
    RamTableRefusalError,
    RamTables,
    load_ram_tables,
    slot_layout,
)
from src.analysis.rom_map import RomMap
from src.collection import tuning_profile
from src.collection.can_bus import bus_factory
from src.collection.kline.profile import load_kline_profile
from src.config import CanaryConfig
from src.control.ecu_flash_job import flash_attempts
from src.control.ram_table_job import (
    RAM_TABLES_LEDGER,
    RamTableJob,
    VehicleTables,
    over_can,
    over_kline,
)
from src.control.ram_table_keeper import RamTableKeeper
from src.control.ram_table_receiver import receiver_session
from src.control.rom_backup_recipe import ROM_BACKUP_FILE, load_backup_recipe
from src.control.rom_library import RomLibrary, RomNotFoundError
from src.dashboard.app_context import AppContext, mount_router
from src.dashboard.routes.ecu_flash import read_flash_signals
from src.strict_model import StrictModel
from src.timefmt import assume_utc
from src.vehicle.profiles.scope import config_data_file
from src.vehicle_state import running_replay_id
from src.yaml_load import load_yaml_model


class RamTablePreviewRequest(StrictModel):
    """``image_sha256`` has no default: ``null`` means the flashed table, and
    going back to it is asked for, not fallen into."""

    image_sha256: str | None = Field(pattern="^[0-9a-f]{64}$")


class RamTableChangeRequest(RamTablePreviewRequest):
    #: The preview's ``target_id``: what was looked at is what is sent.
    confirm_target_id: str = Field(min_length=1)


def vehicle_tables(config: CanaryConfig, library: RomLibrary) -> VehicleTables:
    """The RAM-table facts for the ECM on the bus, by the calibration it reports."""
    reported = tuning_profile.calibration_snapshot()["ecu_calibration_id"]
    if reported is None:
        raise RamTableRefusalError(
            "no_calibration",
            "the ECM has not reported its calibration id yet. With the key on, CANary reads it "
            "about a minute after it starts",
        )
    match = library.map_for_calibration(str(reported))
    if match.rom_map is None or match.reason is not None:
        raise RamTableRefusalError(
            "no_rom_map", f"no ROM map on this install describes calibration {reported}"
        )
    path = config_data_file(config, RAM_TABLES_FILE).path
    program = library.canary_program(str(reported))
    if program is not None:
        limits = load_yaml_model(path, RamTables).model
        return _canary_tables(config, program, limits, match.rom_map)
    spec = load_ram_tables(path, match.rom_map)
    if str(reported) not in spec.calibration_ids:
        raise RamTableRefusalError(
            "not_supported",
            f"the ECM runs {reported}; only {', '.join(spec.calibration_ids)} is known to run "
            "its tables from RAM",
        )
    address = load_kline_profile(config.daemon.kline_profile).ecm_address
    return over_kline(spec, slot_layout(spec, match.rom_map), address)


def _canary_tables(
    config: CanaryConfig, program: CanaryProgram, limits: RamTables, rom_map: RomMap
) -> VehicleTables:
    """An ECM running CANary's own ROM: ``rom_map`` is that ROM's, derived from the map
    of the tuned one, and ``limits`` are the same ones (``ram_tables.yaml``)."""
    tuned = program.calibration.calibration_id.was
    if tuned not in limits.calibration_ids:
        raise RamTableRefusalError(
            "not_supported",
            f"{RAM_TABLES_FILE} is not for {tuned}, the calibration this ROM was built from",
        )
    receiver = program.receiver
    layout = receiver_layout(receiver, limits, rom_map)
    block = receiver_config(receiver, limits, rom_map)
    recipe = load_backup_recipe(config_data_file(config, ROM_BACKUP_FILE).path, None)
    return over_can(
        layout,
        lambda: receiver_session(
            open_bus=lambda: bus_factory(config.hardware.can),
            spec=receiver,
            layout=layout,
            config=block,
            recipe=recipe,
        ),
    )


def flashed_images(library: RomLibrary, flash_jobs_dir: Path) -> Iterator[tuple[str, bytes]]:
    """The images the ECM is known to have held that the library has, newest first: the
    flash history's, which the operator keeps, the ones CANary wrote itself, and the ones
    CANary read out of the ECM."""
    recorded = [
        (
            datetime.fromisoformat(attempt["finished_at"]),
            f"{attempt['image_sha256'][:12]} (flashed by CANary)",
            attempt["image_sha256"],
        )
        for attempt in flash_attempts(flash_jobs_dir)
        if attempt["ok"] and not attempt.get("rehearsal")
    ]
    recorded += [
        (assume_utc(datetime.fromisoformat(at)), f"{sha256[:12]} (read from the ECM)", sha256)
        for at, sha256 in library.ecu_reads()
    ]
    registry = library.registry()
    revision = None if registry is None else registry.at(datetime.now(UTC))
    if revision is not None and revision.image_sha256 is not None:
        recorded.append((assume_utc(revision.flashed_at), revision.revision, revision.image_sha256))
    for _, name, sha256 in sorted(recorded, reverse=True):
        try:
            yield name, library.image(sha256)
        except RomNotFoundError:
            continue


def register_ram_table_routes(app: FastAPI, ctx: AppContext) -> None:
    config: CanaryConfig = ctx.config
    library: RomLibrary = app.state.rom_library
    router = ctx.router()
    job: RamTableJob | None = getattr(app.state, "ram_table_job", None)
    if job is None and ctx.audit_logger is not None:
        job = RamTableJob(
            vehicle=lambda: vehicle_tables(config, library),
            image_for=library.image,
            flashed_images=lambda: flashed_images(library, config.daemon.flash_jobs_dir),
            signals=lambda: read_flash_signals(config, ctx),
            audit=ctx.audit_logger,
            ledger=config.daemon.flash_jobs_dir / RAM_TABLES_LEDGER,
            session_dir=lambda: ctx.session.writer_session_dir(),
            publish=ctx.publish_control_event,
        )
    app.state.ram_table_job = job
    keeper: RamTableKeeper | None = None
    if job is not None and ctx.live_source is not None:
        keeper = RamTableKeeper(
            job,
            ecm_heard=lambda: ctx.live_source.ecm_heard,
            replaying=lambda: running_replay_id(ctx.replay_controller) is not None,
            signals=lambda: read_flash_signals(config, ctx),
            publish=ctx.publish_control_event,
        )
    app.state.ram_table_keeper = keeper

    def with_reload(state: dict[str, Any]) -> dict[str, Any]:
        """The job's state, less what stopped being true when the ECM did, and whose
        program the ECM runs: only CANary's own takes a temporary tune (W13)."""
        reported = tuning_profile.calibration_snapshot()["ecu_calibration_id"]
        ours = reported is not None and library.canary_program(str(reported)) is not None
        state = {**state, "canary_rom": None if reported is None else ours}
        if keeper is None:
            return {**state, "reload": None}
        tables = state["tables"] if keeper.ecm_talking else None
        return {**state, "tables": tables, "reload": keeper.state()}

    async def call(work: Callable[[RamTableJob], dict[str, Any]]) -> dict[str, Any]:
        if job is None:
            raise HTTPException(409, "this install has no control audit log, so it sends nothing")
        try:
            return await run_in_threadpool(work, job)
        except RomNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ValueError, OSError) as exc:  # a refusal, or a vehicle file that will not load
            raise HTTPException(409, str(exc)) from exc

    @router.get("/control/ecu/ram-tables")
    async def get_ram_tables() -> dict[str, Any]:
        """What the ECM was last read to run, and how the last operation ended."""
        return await call(lambda it: with_reload(it.state()))

    @router.post("/control/ecu/ram-tables/read", status_code=202)
    async def post_ram_tables_read() -> dict[str, Any]:
        """Start reading the live and flashed tables from the ECM. Writes nothing."""
        return await call(lambda it: with_reload(it.start_read()))

    @router.post("/control/ecu/ram-tables/preview")
    async def post_ram_tables_preview(request: RamTablePreviewRequest) -> dict[str, Any]:
        """What sending this image's table would change. Sends nothing."""
        return await call(lambda it: it.preview(request.image_sha256))

    @router.post("/control/ecu/ram-tables", status_code=202)
    async def post_ram_tables(request: RamTableChangeRequest) -> dict[str, Any]:
        """Start the change a preview showed. Volatile: an ECM restart undoes it."""
        return await call(
            lambda it: with_reload(it.start_apply(request.image_sha256, request.confirm_target_id))
        )

    @router.post("/control/ecu/ram-tables/stop-reloading")
    async def post_ram_tables_stop_reloading() -> dict[str, Any]:
        """Stop loading the approved change again after an ECM restart. Sends nothing."""
        return await call(lambda it: with_reload(it.stop_reloading()))

    mount_router(app, router)


__all__ = [
    "RamTableChangeRequest",
    "RamTablePreviewRequest",
    "flashed_images",
    "register_ram_table_routes",
    "vehicle_tables",
]
