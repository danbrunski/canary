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

**No MCP tool mirrors these.** Every other control route has one, but an
agent-callable flash would let the agent supply both the request and its
confirmations, which is exactly the hole the confirmations exist to close.
The read side (``/control/rom/backup``) set the same precedent with no MCP
tool. ``tests/test_nonvolatile_write.py`` pins it.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from src.config import CanaryConfig
from src.control.ecu_flash_job import EcuFlashJob, FlashRefusedError
from src.dashboard.app_context import AppContext
from src.strict_model import StrictModel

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
    #: The revision name to record once the write has read back. Omitted, the
    #: flash still happens and is still in the sidecar; only the tune history
    #: goes unwritten.
    revision: str | None = None
    notes: str = ""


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
    job: EcuFlashJob | None = getattr(app.state, "ecu_flash_job", None)
    app.state.ecu_flash_job = job

    def _unavailable() -> dict[str, Any]:
        return {
            "status": "unavailable",
            "detail": flash_unavailable_reason(config, job) or "",
            "preconditions": [],
        }

    @router.get("/control/ecu/flash")
    async def get_ecu_flash() -> dict[str, Any]:
        if job is None:
            return _unavailable()
        state: dict[str, Any] = await run_in_threadpool(job.state)
        checks = await run_in_threadpool(job.preconditions)
        return {**state, "preconditions": checks, "transport": config.ecu_flash.transport}

    @router.post("/control/ecu/flash", status_code=202)
    async def post_ecu_flash(request: EcuFlashRequest) -> dict[str, Any]:
        """Start one flash. 409 names every precondition that refused it."""
        if job is None:
            raise HTTPException(409, _unavailable()["detail"])
        try:
            result: dict[str, Any] = await run_in_threadpool(
                lambda: job.start(
                    image_sha256=request.image_sha256,
                    operator_confirmed_image_sha256=request.confirm_image_sha256,
                    operator_confirmed_ecu=request.confirm_ecu,
                    revision=request.revision,
                    notes=request.notes,
                )
            )
        except FlashRefusedError as exc:
            raise HTTPException(409, str(exc)) from exc
        return result

    @router.get("/control/ecu/flash/history")
    async def get_ecu_flash_history() -> dict[str, Any]:
        import json

        directory = config.daemon.flash_jobs_dir
        attempts: list[dict[str, Any]] = []
        if directory.is_dir():
            for path in sorted(directory.glob("flash-*.json"), reverse=True):
                try:
                    attempts.append(json.loads(path.read_text()))
                except (OSError, ValueError):
                    attempts.append({"ok": False, "detail": f"unreadable sidecar {path.name}"})
        return {"attempts": attempts}

    app.include_router(router)


__all__ = [
    "FLASH_MUTATION_ROUTES",
    "EcuFlashRequest",
    "flash_unavailable_reason",
    "register_ecu_flash_routes",
]
