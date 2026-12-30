"""The ROM library, image compare and the ECU backup job (W08.3-W08.5, W08.7).

Every route requires the control token, like ``/control/rom/inspect``. The
library stores plain images per vehicle under ``daemon.rom_library_dir``
(outside the checkout); the backup job reads the ECU's flash with the
vehicle's recipe (its profile's, else its platform's) and stores the result as
``source: ecu_read``, whether or not the vehicle has a ROM map yet. The same
read, four bytes long, answers which format the live ECU is in. Nothing here
writes the ECU.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from src.collection import tuning_profile
from src.collection.can_bus import bus_factory
from src.control.canary_rom import make_canary_rom
from src.control.capture import CaptureController
from src.control.ecu_format import read_ecu_format
from src.control.rom_backup import (
    ROM_BACKUP_FILE,
    BackupRefusedError,
    RomBackupJob,
    recipe_extent,
)
from src.control.rom_backup_wire import ReadAbortedError
from src.control.rom_library import (
    RomLibrary,
    RomLibraryError,
    RomNotFoundError,
    valid_sha,
)
from src.dashboard.app_context import AppContext, mount_router
from src.dashboard.readers import read_vehicle_reading
from src.dashboard.routes.rom_maps import library_trace_context, read_rom_upload
from src.strict_model import StrictModel
from src.vehicle.platforms import VehicleDataFile
from src.vehicle.profiles import active_registry
from src.vehicle.profiles import profile_dir as vehicle_profile_dir
from src.vehicle.profiles.scope import config_data_file
from src.vehicle.tune_revisions import TuneRevisionRegistry


class RomLabelRequest(StrictModel):
    """``PATCH /control/rom/library/{sha}``: the label is the only editable field."""

    label: str | None


def capture_activity(capture_controller: CaptureController | None) -> str | None:
    """An active profile capture or capture window, named; ``None`` when idle.

    The same fact ``scripts/restart_canary.sh`` refuses on
    (``/status.capture_profile.active``), plus labelled capture windows.
    """
    if tuning_profile.is_active():
        return f"capture profile {tuning_profile.active_profile_name()!r} is active"
    if capture_controller is not None:
        current = capture_controller.current_capture()
        if current is not None:
            return f"capture window {current.purpose or current.capture_id!r} is active"
    return None


def _download_name(entry: dict[str, Any]) -> str:
    stem = entry.get("label") or entry.get("filename") or entry.get("calibration_id") or "rom"
    stem = re.sub(r"\.(bin|osirisrom)$", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_") or "rom"
    return f"{stem}-{entry['sha256'][:8]}.bin"


def register_rom_library_routes(app: FastAPI, ctx: AppContext) -> RomBackupJob:
    """Register the library, compare and backup routes; returns the job."""
    config, dids_path = ctx.config, ctx.dids_path
    router = ctx.router()
    profile = vehicle_profile_dir(config)

    def registry() -> TuneRevisionRegistry | None:
        # May raise (a conflicting or malformed flash history): the library
        # reports that as revision_match status "unknown" with the reason.
        return active_registry(config)

    def recipe_file() -> VehicleDataFile:
        return config_data_file(config, ROM_BACKUP_FILE)

    library = RomLibrary(
        config.daemon.rom_library_dir,
        profile_dir=profile,
        registry=registry,
        extent_spec=lambda: recipe_extent(recipe_file),
        map_lookup=config.rom_map_lookup,
    )
    job = RomBackupJob(
        recipe_file=recipe_file,
        library=library,
        open_bus=lambda: bus_factory(config.hardware.can),
        vehicle=lambda: read_vehicle_reading(
            config, live_source=ctx.live_source, replay_controller=ctx.replay_controller
        ),
        capture_active=lambda: capture_activity(ctx.capture_controller),
        ecu_calibration_id=lambda: tuning_profile.calibration_snapshot()["ecu_calibration_id"],
        obd_source=config.collection.obd_source,
        publish=ctx.publish_control_event,
        when_done=lambda: app.state.eeprom_job.start_after_backup(),
    )
    app.state.rom_library = library
    app.state.rom_backup_job = job

    def ecu_format() -> dict[str, Any]:
        return read_ecu_format(
            read_memory=job.read_memory,
            library=library,
            ecu_calibration_id=lambda: tuning_profile.calibration_snapshot()["ecu_calibration_id"],
        )

    # Daemon shutdown (or restart) mid-read: cancel the job so it sends the
    # recipe's exit sequence, releases the ECM and records its end event
    # instead of vanishing with the process. Composed around whatever
    # lifespan the app already has.
    previous_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _lifespan(lifespan_app: Any) -> AsyncIterator[Any]:
        async with previous_lifespan(lifespan_app) as state:
            try:
                yield state
            finally:
                await run_in_threadpool(job.shutdown)

    app.router.lifespan_context = _lifespan

    def _sha(sha: str) -> str:
        if not valid_sha(sha):
            raise HTTPException(404, f"no ROM library entry {sha!r}")
        return sha

    async def _call(fn: Any, *args: Any) -> Any:
        try:
            return await run_in_threadpool(fn, *args)
        except RomNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(
                409, f"ROM map definition unavailable for this vehicle: {exc}"
            ) from exc
        except (RomLibraryError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/control/rom/library")
    async def post_rom_library(
        request: Request, filename: str = Query(min_length=1, max_length=255)
    ) -> dict[str, Any]:
        """Octet-stream upload: a plain image or an ``.OsirisROM``. Refusals
        name the cause (422); over 2 MiB is 413."""
        body = await read_rom_upload(
            request,
            wrong_type="Send the ROM file as application/octet-stream",
            too_large="ROM exceeds the 2 MiB upload limit",
        )
        entry, created = await _call(library.add_upload, body, filename)
        return {**entry, "created": created}

    @router.get("/control/rom/library")
    async def get_rom_library() -> dict[str, Any]:
        entries = await _call(library.entries)
        return {"entries": entries, "count": len(entries)}

    @router.get("/control/rom/library/{sha}")
    async def get_rom_library_entry(sha: str) -> dict[str, Any]:
        result: dict[str, Any] = await _call(library.describe, _sha(sha))
        return result

    @router.post("/control/rom/library/{sha}/canary-rom")
    async def post_canary_rom(sha: str) -> dict[str, Any]:
        """CANary's own ROM with this tune's tables, stored in the library. Sends nothing
        to the ECM. 422 names the refusal (``no_program``: nothing in the library has the
        program to build it from)."""
        entry, created = await _call(make_canary_rom, library, _sha(sha))
        return {**entry, "created": created}

    @router.get("/control/rom/library/{sha}/download")
    async def get_rom_library_download(sha: str) -> Response:
        image = await _call(library.image, _sha(sha))
        entry = await _call(library.entry, sha)
        return Response(
            content=image,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{_download_name(entry)}"'},
        )

    @router.get("/control/rom/library/{sha}/tables")
    async def get_rom_library_tables(sha: str) -> dict[str, Any]:
        result: dict[str, Any] = await _call(library.tables, _sha(sha))
        return result

    @router.get("/control/rom/library/{sha}/trace")
    async def get_rom_library_trace(sha: str) -> dict[str, Any]:
        """The live overlay's inputs for one image (ROM Editor): the vehicle's
        trace definitions per table kind, the live providers, and whether this
        image is the revision recorded as running now. Read-only; the image's
        cells and axes are ``GET .../tables``. 409 when the vehicle has no
        ``rom_viewer.yaml``; 422 ``map_slot_mismatch`` when ``rom_targets.yaml``
        and ``fuel_comp_fit.yaml`` declare different slots."""
        _sha(sha)
        await _call(library.entry, sha)  # 404 for an image not in the library
        result: dict[str, Any] = await _call(
            lambda: library_trace_context(profile, dids_path, sha=sha, revisions=registry())
        )
        return result

    @router.patch("/control/rom/library/{sha}")
    async def patch_rom_library_entry(sha: str, request: RomLabelRequest) -> dict[str, Any]:
        result: dict[str, Any] = await _call(library.set_label, _sha(sha), request.label)
        return result

    @router.delete("/control/rom/library/{sha}")
    async def delete_rom_library_entry(sha: str) -> dict[str, Any]:
        await _call(library.delete, _sha(sha))
        return {"deleted": sha}

    @router.get("/control/rom/compare")
    async def get_rom_compare(
        a: str = Query(min_length=64, max_length=64), b: str = Query(min_length=64, max_length=64)
    ) -> dict[str, Any]:
        result: dict[str, Any] = await _call(library.compare, _sha(a), _sha(b))
        return result

    @router.get("/control/rom/backup")
    async def get_rom_backup() -> dict[str, Any]:
        result: dict[str, Any] = await run_in_threadpool(job.state)
        return result

    @router.post("/control/rom/backup", status_code=202)
    async def post_rom_backup() -> dict[str, Any]:
        """Start the read. 409 names every precondition that refused it."""
        try:
            result: dict[str, Any] = await run_in_threadpool(job.start)
        except BackupRefusedError as exc:
            raise HTTPException(409, str(exc)) from exc
        return result

    @router.post("/control/rom/backup/cancel")
    async def post_rom_backup_cancel() -> dict[str, Any]:
        try:
            result: dict[str, Any] = await run_in_threadpool(job.cancel)
        except BackupRefusedError as exc:
            raise HTTPException(409, str(exc)) from exc
        return result

    @router.post("/control/ecu/format")
    async def post_ecu_format() -> dict[str, Any]:
        """Read which format (stock or patched) the ECU on the bus is in.

        A ``POST`` because it transmits: polling pauses for about a second while
        four bytes are read. 409 names what refused it before anything was sent;
        502 is a read that started and failed. Writes nothing.
        """
        try:
            verdict: dict[str, Any] = await run_in_threadpool(ecu_format)
        except BackupRefusedError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ReadAbortedError as exc:
            raise HTTPException(502, f"the ECU's format could not be read: {exc}") from exc
        ctx.publish_control_event("ecu_format.read", "ok", verdict)
        return verdict

    mount_router(app, router)
    return job


__all__ = [
    "RomLabelRequest",
    "capture_activity",
    "register_rom_library_routes",
]
