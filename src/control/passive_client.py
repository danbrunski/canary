"""HTTP client for the daemon's passive mode, as seen from a separate process (R06.1).

A standalone tool that transmits on the diagnostic CAN (``tools/did_log``,
``batch_probe``, ``probe_local_identifier`` ...) shares the bus with the
daemon's OBD scheduler. The daemon's own ``tx_gate`` only silences the daemon;
the tool learns whether it is silent by asking ``GET /control/passive``. This
module is that question. ``tools/_bus_tool.require_passive`` turns the answer
into the verdict ``open_client`` demands.

Stdlib-only (``urllib``) so a tool can run from a bare checkout. The HTTP and
token half is :mod:`src.control.daemon_http`.
"""

from __future__ import annotations

import json
import urllib.error
from collections.abc import Callable
from dataclasses import dataclass

from src.control.daemon_http import open_url


@dataclass(frozen=True)
class PassiveStatus:
    armed: bool
    ttl_remaining_seconds: float | None
    detail: str


PassiveChecker = Callable[[], PassiveStatus]


def http_passive_checker(
    base_url: str, token: str | None, *, timeout: float = 2.0
) -> PassiveChecker:
    """``GET {base_url}/control/passive`` -> :class:`PassiveStatus`.

    Any failure (unreachable, auth refused, unexpected shape) reads as NOT
    armed: a daemon we cannot see may have restarted, and a restart comes
    back with passive off and its scheduler polling.
    """
    url = base_url.rstrip("/") + "/control/passive"

    def _check() -> PassiveStatus:
        try:
            with open_url(url, timeout=timeout, token=token) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return PassiveStatus(False, None, f"GET {url} -> HTTP {exc.code}")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return PassiveStatus(False, None, f"GET {url} failed: {exc}")
        passive = body.get("passive") if isinstance(body, dict) else None
        if not isinstance(passive, dict) or "enabled" not in passive:
            return PassiveStatus(False, None, f"GET {url}: unexpected response {body!r}")
        ttl = passive.get("ttl_remaining_seconds")
        ttl_value = float(ttl) if isinstance(ttl, int | float) else None
        armed = passive["enabled"] is True
        return PassiveStatus(armed, ttl_value, "armed" if armed else "passive mode is off")

    return _check


def passive_problem(status: PassiveStatus, check_seconds: float) -> str | None:
    """Why a tool must not (continue to) transmit, or ``None`` if it may.

    Armed is not enough: a TTL shorter than the tool's re-check interval means
    the daemon resumes polling before the tool next looks.
    """
    if not status.armed:
        return status.detail
    ttl = status.ttl_remaining_seconds
    if ttl is not None and ttl < check_seconds:
        return (
            f"passive TTL {ttl:.1f}s remaining is below the {check_seconds:g}s check "
            "interval; the daemon will resume polling"
        )
    return None


__all__ = [
    "PassiveChecker",
    "PassiveStatus",
    "http_passive_checker",
    "passive_problem",
]
