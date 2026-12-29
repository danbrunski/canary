"""The ECM's RAM tables over HTTP: read, preview, change (W11.C).

A change is volatile. Nothing here reaches flash, and a restart of the ECM loads
the flashed table again, so none of this needs the flash routes' permission. It
does need the vehicle parked, which :mod:`src.control.ram_table_writer` checks
before every request it sends.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import Field

from src.analysis.ram_tables import RAM_TABLES_FILE, RamTableRefusalError, load_ram_tables
from src.collection import tuning_profile
from src.collection.kline.profile import load_kline_profile
from src.config import CanaryConfig
from src.control.ram_table_job import RAM_TABLES_LEDGER, RamTableJob, VehicleTables
from src.control.rom_library import RomLibrary, RomNotFoundError
from src.dashboard.app_context import AppContext, mount_router
from src.dashboard.routes.ecu_flash import read_flash_signals
from src.strict_model import StrictModel
from src.vehicle.profiles.scope import config_data_file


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
            "no_calibration", "the ECM has not reported its calibration id yet; is the key on?"
        )
    match = library.map_for_calibration(str(reported))
    if match.rom_map is None or match.reason is not None:
        raise RamTableRefusalError(
            "no_rom_map", f"no ROM map on this install describes calibration {reported}"
        )
    spec = load_ram_tables(config_data_file(config, RAM_TABLES_FILE).path, match.rom_map)
    if str(reported) not in spec.calibration_ids:
        raise RamTableRefusalError(
            "not_supported",
            f"the ECM runs {reported}; only {', '.join(spec.calibration_ids)} is known to run "
            "its tables from RAM",
        )
    address = load_kline_profile(config.daemon.kline_profile).ecm_address
    return VehicleTables(spec=spec, rom_map=match.rom_map, ecm_address=address)


def flashed_image(library: RomLibrary) -> tuple[str, bytes] | None:
    """The image the flash history says the ECM holds, when the library has it."""
    registry = library.registry()
    revision = None if registry is None else registry.at(datetime.now(UTC))
    if revision is None or revision.image_sha256 is None:
        return None
    try:
        return revision.revision, library.image(revision.image_sha256)
    except RomNotFoundError:
        return None


def register_ram_table_routes(app: FastAPI, ctx: AppContext) -> None:
    config: CanaryConfig = ctx.config
    library: RomLibrary = app.state.rom_library
    router = ctx.router()
    job: RamTableJob | None = getattr(app.state, "ram_table_job", None)
    if job is None and ctx.audit_logger is not None:
        job = RamTableJob(
            vehicle=lambda: vehicle_tables(config, library),
            image_for=library.image,
            flashed_image=lambda: flashed_image(library),
            signals=lambda: read_flash_signals(config, ctx),
            audit=ctx.audit_logger,
            ledger=config.daemon.flash_jobs_dir / RAM_TABLES_LEDGER,
            session_dir=lambda: ctx.session.writer_session_dir(),
            publish=ctx.publish_control_event,
        )
    app.state.ram_table_job = job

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
        return await call(RamTableJob.state)

    @router.post("/control/ecu/ram-tables/read", status_code=202)
    async def post_ram_tables_read() -> dict[str, Any]:
        """Start reading the live and flashed tables from the ECM. Writes nothing."""
        return await call(RamTableJob.start_read)

    @router.post("/control/ecu/ram-tables/preview")
    async def post_ram_tables_preview(request: RamTablePreviewRequest) -> dict[str, Any]:
        """What sending this image's table would change. Sends nothing."""
        return await call(lambda it: it.preview(request.image_sha256))

    @router.post("/control/ecu/ram-tables", status_code=202)
    async def post_ram_tables(request: RamTableChangeRequest) -> dict[str, Any]:
        """Start the change a preview showed. Volatile: an ECM restart undoes it."""
        return await call(
            lambda it: it.start_apply(request.image_sha256, request.confirm_target_id)
        )

    mount_router(app, router)


__all__ = [
    "RamTableChangeRequest",
    "RamTablePreviewRequest",
    "flashed_image",
    "register_ram_table_routes",
    "vehicle_tables",
]
