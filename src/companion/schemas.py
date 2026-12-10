"""Request schemas for the companion API."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from src.strict_model import StrictModel


class ImportSessionRequest(StrictModel):
    archive_b64: str
    source_host: str | None = None
    index_with_config: bool = True


class SelectPiRequest(StrictModel):
    """``POST /companion/pi``: the daemon to link to, as a host or a base URL."""

    base_url: str


class SyncSessionRequest(StrictModel):
    pi_host: str | None = None
    token: str | None = None
    pin: bool = False
    pin_reason: str | None = "synced to companion library"
    index_with_config: bool = True
    verify_checksum: bool = True


class JobSubmitRequest(StrictModel):
    kind: str
    params: dict[str, Any] = Field(default_factory=dict)


class SessionMetadataRequest(StrictModel):
    metadata: dict[str, Any] = Field(default_factory=dict)
    merge: bool = True


class SessionPinRequest(StrictModel):
    reason: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ModelUploadRequest(StrictModel):
    artifact_b64: str
    manifest: dict[str, Any]


class PublishModelRequest(StrictModel):
    pi_host: str | None = None
    token: str | None = None
    artifact_path: str | None = None
    manifest_path: str | None = None
    model_id: str | None = None


__all__ = [
    "ImportSessionRequest",
    "JobSubmitRequest",
    "ModelUploadRequest",
    "PublishModelRequest",
    "SessionMetadataRequest",
    "SelectPiRequest",
    "SessionPinRequest",
    "SyncSessionRequest",
]
