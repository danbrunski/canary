"""The ECM's EEPROM over HTTP: read it, list the copies, look at one, compare two (W14).

Nothing here can write the EEPROM (:mod:`src.control.eeprom_read`). A copy holds the VIN and
probably immobilizer data. Every answer leaves those records' values out; the bytes
themselves leave only by the download route.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import yaml
from fastapi import FastAPI, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response

from src.analysis.eeprom import EEPROM_FILE, compare, decode
from src.collection import tuning_profile
from src.collection.can_bus import bus_factory
from src.control.eeprom_job import EepromJob, EepromReadRefusedError
from src.control.eeprom_store import EepromCopyNotFoundError, EepromStore
from src.dashboard.app_context import AppContext, mount_router
from src.dashboard.readers import read_vehicle_reading
from src.dashboard.routes.rom_library import capture_activity
from src.vehicle.profiles.scope import config_data_file


def register_eeprom_routes(app: FastAPI, ctx: AppContext) -> EepromJob:
    config = ctx.config
    router = ctx.router()
    store = EepromStore(config.daemon.eeprom_dir)
    job = EepromJob(
        recipe_file=lambda: config_data_file(config, EEPROM_FILE),
        store=store,
        open_bus=lambda: bus_factory(config.hardware.can),
        vehicle=lambda: read_vehicle_reading(
            config, live_source=ctx.live_source, replay_controller=ctx.replay_controller
        ),
        capture_active=lambda: capture_activity(ctx.capture_controller),
        ecu_calibration_id=lambda: tuning_profile.calibration_snapshot()["ecu_calibration_id"],
        vehicle_vin=lambda: config.vehicle.vin,
        obd_source=config.collection.obd_source,
        publish=ctx.publish_control_event,
    )
    app.state.eeprom_job = job

    # A daemon that stops during a read first gives the ECM its normal session back.
    previous_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _lifespan(lifespan_app: Any) -> AsyncIterator[Any]:
        async with previous_lifespan(lifespan_app) as state:
            try:
                yield state
            finally:
                await run_in_threadpool(job.shutdown)

    app.router.lifespan_context = _lifespan

    async def call[T](work: Callable[[], T]) -> T:
        try:
            return await run_in_threadpool(work)
        except EepromCopyNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (EepromReadRefusedError, ValueError, OSError, yaml.YAMLError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/control/ecu/eeprom")
    async def get_eeprom() -> dict[str, Any]:
        """The read's state, whether one can start, and the kept copies, newest first."""
        return await call(lambda: {"read": job.state(), "copies": store.entries()})

    @router.post("/control/ecu/eeprom/read", status_code=202)
    async def post_eeprom_read() -> dict[str, Any]:
        """Start reading. 409 names everything that is in the way. Writes nothing."""
        return await call(job.start)

    @router.get("/control/ecu/eeprom/compare")
    async def get_eeprom_compare(
        a: str = Query(max_length=32), b: str = Query(max_length=32)
    ) -> dict[str, Any]:
        """The records that differ between two copies."""
        return await call(
            lambda: {
                "a": store.entry(a),
                "b": store.entry(b),
                **compare(store.data(a), store.data(b), job.recipe()),
            }
        )

    @router.get("/control/ecu/eeprom/{copy_id}")
    async def get_eeprom_copy(copy_id: str) -> dict[str, Any]:
        """One copy in words."""
        return await call(
            lambda: {"copy": store.entry(copy_id), **decode(store.data(copy_id), job.recipe())}
        )

    @router.get("/control/ecu/eeprom/{copy_id}/download")
    async def get_eeprom_download(copy_id: str) -> Response:
        """The chip's bytes, VIN and all."""
        data = await call(lambda: store.data(copy_id))
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="ecm-eeprom-{copy_id}.bin"',
                "Cache-Control": "no-store",
            },
        )

    mount_router(app, router)
    return job


__all__ = ["register_eeprom_routes"]
