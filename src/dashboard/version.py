"""Best-effort version helpers for dashboard metadata endpoints."""

from __future__ import annotations

from src.git_output import git_output


def _canary_version() -> str:
    """Best-effort package version for the OpenAPI doc."""
    try:
        from importlib.metadata import version

        return version("canary")
    except Exception:  # noqa: BLE001 — anything goes wrong, fall back
        return "0.0.0"


def _git_sha() -> str | None:
    out = git_output("rev-parse", "--short", "HEAD", timeout=2)
    return (out.strip() or None) if out is not None else None


__all__ = ["_canary_version", "_git_sha"]
