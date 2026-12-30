"""Software update from the UI (phone-ui P3.2).

``GET /control/update`` reads what is installed, the last check, and the root
runner's status; ``POST /control/update`` files a ``check`` or ``update``
request for ``canary-update.path``. The daemon never updates anything itself
(it has no privileges to): see :mod:`src.control.updater` for the contract.

Every refusal happens here, before a request exists: a capture or ECU backup
an update would end, a run already in progress, no default route, and a
trigger that is not installed. ``canary-update`` keeps its own refusals as
well; these are the ones a phone can be told about at once.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException

from src.control.queued_update import (
    cancel_queued_update,
    queue_update,
    queued_update_path,
    read_queued_update,
)
from src.control.updater import (
    UpdatePaths,
    active_work,
    has_default_route,
    new_request,
    pending_request,
    read_status,
    refusal,
    write_request,
)
from src.dashboard.app_context import AppContext
from src.dashboard.version import _canary_version, _git_sha
from src.strict_model import StrictModel


class UpdateActionRequest(StrictModel):
    """``check`` fetches and compares; ``update`` runs ``canary-update``.
    ``full`` (update only) runs every deploy step regardless of the diff.
    ``when: "parked"`` (update only) queues it: nothing refuses it now, and the
    daemon files it once the ECM has been silent for ten minutes."""

    action: Literal["check", "update"]
    full: bool = False
    when: Literal["now", "parked"] = "now"


def update_snapshot(paths: UpdatePaths, queue: Path, *, now: float | None = None) -> dict[str, Any]:
    """The ``update`` payload both routes return."""
    current = time.time() if now is None else now
    status = read_status(paths.status, now=current)
    last_check = status.pop("last_check", None)
    return {
        "installed": {"version": _canary_version(), "sha": _git_sha()},
        "status": status,
        "last_check": last_check,
        "pending_request": pending_request(paths, now=current),
        # An update waiting for the vehicle to be parked, or null.
        "queued": read_queued_update(queue),
        "trigger_installed": paths.trigger_unit.exists(),
        "internet": {"default_route": has_default_route(paths.proc_net)},
        # What an update would end right now; the update action refuses on it.
        "blocked_by": active_work(),
    }


def build_router(ctx: AppContext) -> APIRouter:
    router = ctx.router()
    paths = ctx.update_paths
    queue = queued_update_path(ctx.config)

    @router.get("/control/update")
    def get_update() -> dict[str, Any]:
        return {"update": update_snapshot(paths, queue)}

    @router.post("/control/update", status_code=202)
    def post_update(request: UpdateActionRequest) -> dict[str, Any]:
        if request.full and request.action != "update":
            raise HTTPException(status_code=422, detail="'full' applies only to the update action")
        now = time.time()
        if request.when == "parked":
            if request.action != "update":
                raise HTTPException(
                    status_code=422, detail="'when' applies only to the update action"
                )
            try:
                queued = queue_update(queue, full=request.full, now=now)
            except OSError as exc:
                raise HTTPException(
                    status_code=503, detail=f"update queue not writable ({queue}): {exc}"
                ) from exc
            ctx.publish_control_event("update.queue", "ok", queued)
            return {"queued": queued, "update": update_snapshot(paths, queue, now=now)}
        refused = refusal(paths, request.action, now)
        if refused is not None:
            raise HTTPException(status_code=refused[0], detail=refused[1])
        filed = new_request(request.action, full=request.full, now=now)
        try:
            write_request(filed, paths.request)
        except OSError as exc:
            raise HTTPException(
                status_code=503,
                detail=f"update request not writable ({paths.request}): {exc}",
            ) from exc
        payload = {"request": filed.to_dict(), "update": update_snapshot(paths, queue, now=now)}
        ctx.publish_control_event("update.request", "ok", filed.to_dict())
        return payload

    @router.delete("/control/update/queued")
    def delete_queued_update() -> dict[str, Any]:
        cancelled = cancel_queued_update(queue)
        ctx.publish_control_event("update.queue_cancel", "ok", {"cancelled": cancelled})
        return {"cancelled": cancelled, "update": update_snapshot(paths, queue)}

    return router
