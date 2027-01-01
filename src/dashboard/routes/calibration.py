"""Authenticated calibration history and RAM verification routes."""

from __future__ import annotations

import threading
from datetime import datetime
from functools import partial
from typing import Any

import can
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from src.analysis.memory_verification import (
    VerifyAbortedError,
    plan_restamp,
    verify_channel,
)
from src.collection import tuning_profile, tx_gate
from src.collection.can_collector import bus_factory
from src.collection.can_obd_client import CanObdClient
from src.control.calibration import (
    active_registry,
    append_flash,
    calibration_payload,
    memory_catalog,
    memory_channels_payload,
    record_memory_stamps,
    record_verify_results,
)
from src.dashboard.app_context import AppContext, mount_router
from src.vehicle.tune_revisions import TuneRevision

#: The verifier's turn on the ECM (see ``tx_gate``).
VERIFY_HOLDER: tx_gate.TurnHolder = "memory_verify"
#: Renewed before every sample, so a wedged verify cannot hold the ECM past
#: it and a long channel cannot outlive it.
VERIFY_TURN_TTL_SECONDS = 60.0
#: One sample of one channel: two or three requests, and a session step for a Mode 01
#: relation. For ``/status`` only.
VERIFY_SAMPLE_SECONDS = 0.05
#: One verify at a time: it can take a minute, too long to keep a second request waiting.
_VERIFY_LOCK = threading.Lock()


def keep_verify_turn(turn: tx_gate.Turn) -> None:
    """Before every sample: stop if the ECM is no longer ours alone, else renew.

    A foreign tester, the K-line reader, passive armed, or the turn having lapsed
    all stop the verify with the cause named.
    """
    if (problem := turn.problem()) is not None:
        raise VerifyAbortedError(f"memory verification stopped: {problem}")
    try:
        turn.renew()
    except tx_gate.TurnLapsedError as exc:
        raise VerifyAbortedError(f"memory verification stopped: {exc}") from exc


class VerifyRequest(BaseModel):
    channels: list[str] = Field(default_factory=list)
    samples: int = Field(default=20, ge=1, le=100)
    record_revision: str | None = None
    carry_reason: str | None = None


class FlashRequest(BaseModel):
    revision: str = Field(min_length=1)
    flashed_at: datetime
    calibration_id: str | None = None
    k: float | None = None
    rom_file: str | None = None
    rom_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    #: sha256 of the plain 1:1 flash image (W08.2). Without it a ROM Library
    #: image or ECU read of this flash cannot be matched to its revision.
    image_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    notes: str = ""


def register_calibration_routes(app: FastAPI, ctx: AppContext) -> None:
    config, dids_path = ctx.config, ctx.dids_path
    router = ctx.router()

    @router.get("/control/calibration")
    def get_calibration() -> dict[str, Any]:
        return calibration_payload(config)

    @router.get("/control/memory-channels")
    def get_memory_channels() -> dict[str, Any]:
        return memory_channels_payload(config, dids_path)

    @router.post("/control/calibration", status_code=201)
    def post_calibration(body: FlashRequest) -> dict[str, Any]:
        try:
            append_flash(config, TuneRevision.model_validate(body.model_dump()))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return calibration_payload(config)

    @router.post("/control/memory-channels/verify")
    def post_verify(body: VerifyRequest) -> dict[str, Any]:
        if not _VERIFY_LOCK.acquire(blocking=False):
            raise HTTPException(
                409, "memory verification refused: another verification is already running"
            )
        try:
            return _verify(body)
        finally:
            _VERIFY_LOCK.release()

    def _verify(body: VerifyRequest) -> dict[str, Any]:
        if tuning_profile.is_active():
            name = tuning_profile.active_profile().name
            raise HTTPException(
                status_code=409,
                detail=f"memory verification is deferred while {name!r} is recording",
            )
        did_map = memory_catalog(config, dids_path)
        wanted = {name.upper() for name in body.channels}
        channels = [
            channel for channel in did_map.memory if not wanted or channel.name.upper() in wanted
        ]
        missing = wanted - {channel.name.upper() for channel in channels}
        if missing:
            raise HTTPException(404, f"unknown memory channels: {', '.join(sorted(missing))}")
        access = did_map.access
        if access is None:
            raise HTTPException(409, "memory catalog has no diagnostic-session access block")
        # The verifier enters 0xC0 and, for a Mode 01 relation, exits to 0x81 on every
        # sample. Beside the poll loop the two would cut across each other's sessions,
        # and a correct address would read as failed.
        try:
            turn = tx_gate.take_turn(
                VERIFY_HOLDER,
                why=f"checking {len(channels)} RAM channels",
                expected_seconds=len(channels) * body.samples * VERIFY_SAMPLE_SECONDS,
                ttl_seconds=VERIFY_TURN_TTL_SECONDS,
            )
        except tx_gate.EcmBusyError as exc:
            raise HTTPException(409, f"memory verification refused: {exc}") from exc
        try:
            try:
                bus = bus_factory(config.hardware.can)
            except (OSError, can.CanError) as exc:
                raise HTTPException(503, f"could not open diagnostic bus: {exc}") from exc
            client: CanObdClient | None = None
            try:
                client = CanObdClient(
                    bus,
                    request_id=access.ecu_request_id,
                    response_id_min=access.ecu_response_id,
                    response_id_max=access.ecu_response_id,
                    turn=turn,
                )
                if access.session is not None and not any(
                    client.enter_diagnostic_session(
                        access.session, request_id=access.ecu_request_id
                    )
                    for _attempt in range(2)  # one retry; any() stops at the first yes
                ):
                    raise HTTPException(
                        503,
                        f"session_entry_refused: session 0x{access.session:02X} was not "
                        "entered after a retry; nothing was verified or recorded",
                    )
                verdicts = []
                for channel in channels:
                    verdicts.append(
                        verify_channel(
                            client,
                            channel,
                            catalog=did_map.memory,
                            samples=body.samples,
                            request_id=access.ecu_request_id,
                            session=access.session,
                            memory_session=access.memory_session,
                            exit_session=access.exit_session,
                            exit_grace_seconds=access.exit_grace_seconds,
                            before_sample=partial(keep_verify_turn, turn),
                        )
                    )
            except VerifyAbortedError as exc:
                # Nothing is recorded: a channel cut off by another tester has
                # not been shown to fail, and the ones before it are re-run.
                raise HTTPException(409, f"{exc}; nothing was recorded") from exc
            finally:
                if client is not None and access.exit_session is not None:
                    try:
                        client.enter_diagnostic_session(
                            access.exit_session,
                            request_id=access.ecu_request_id,
                        )
                    except (OSError, can.CanError):
                        pass
                bus.shutdown()
        finally:
            turn.release()
        record_verify_results(config, {verdict.channel: verdict.outcome for verdict in verdicts})

        notes: list[str] = []
        changed = 0
        if body.record_revision is not None:
            registry = active_registry(config)
            if registry is None or not any(
                revision.revision == body.record_revision for revision in registry.revisions
            ):
                raise HTTPException(409, "record_revision is not present in flash history")
            # Whole windows, so one checked in part is named and left alone.
            windows = {channel.window for channel in channels if channel.window}
            stamps, notes = plan_restamp(
                [c for c in did_map.memory if c in channels or c.window in windows],
                verdicts,
                carry_reason=body.carry_reason,
            )
            changed = record_memory_stamps(config, dids_path, stamps, body.record_revision)
        counts = {
            outcome: sum(verdict.outcome == outcome for verdict in verdicts)
            for outcome in ("pass", "fail", "unverifiable")
        }
        return {
            "verdicts": [verdict.to_dict() for verdict in verdicts],
            "counts": counts,
            "recorded": changed,
            "notes": notes,
            "catalog": str(dids_path),
        }

    mount_router(app, router)


__all__ = ["register_calibration_routes"]
