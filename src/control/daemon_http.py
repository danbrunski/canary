"""Stdlib HTTP to the daemon's control API, and the control token (R30.13).

One place for what a standalone process needs to talk to a daemon without
``httpx`` or an event loop: the base-URL rule, the token precedence, and the
``urllib`` request with its ``Authorization: Bearer`` header. Callers keep
their own error policy (a passive check reads any failure as "not armed", the
desk launcher turns a 422 into a refusal), so :func:`open_url` returns the
``urlopen`` response and lets ``urllib.error`` propagate.

Used by :mod:`src.control.passive_client`, ``tools/_bus_tool.py``,
``scripts/canary_desk.py`` and :mod:`src.companion`.

``scripts/canaryctl.py`` keeps its own copy of these few functions on
purpose: the docs tell an operator to ``scp`` that one file to a laptop with no
checkout, so it must import nothing from ``src``. The copies are pinned equal
by ``tests/test_daemon_http_token.py``. ``scripts/venv_launch.py`` and
``scripts/install_deps.py`` run before any project import for the same reason.

Stdlib-only (``urllib``), so a tool runs from a bare checkout.
"""

from __future__ import annotations

import os
import urllib.request
from pathlib import Path
from typing import Any

#: The Pi's control token file (``scripts/install_pi.sh`` writes it).
DEFAULT_TOKEN_PATH = Path("/etc/canary/control.token")
#: Where a tool on the Pi reaches the daemon. One default for every tool —
#: ``verify_memory_channels`` used ``localhost`` while the rest used 127.0.0.1.
DEFAULT_DAEMON_URL = "http://127.0.0.1:8000"
#: The token environment variable (``daemon.control_token_env``'s default).
TOKEN_ENV = "CANARY_CONTROL_TOKEN"
#: Overrides the token file's path, as in ``install_pi.sh`` and ``scripts/canaryctl.py``.
TOKEN_FILE_ENV = "CANARY_CONTROL_TOKEN_FILE"


def base_url(host: str) -> str:
    """``host`` as a base URL: ``http://`` added when no scheme, no trailing ``/``."""
    base = host.rstrip("/")
    if not base.startswith(("http://", "https://")):
        return f"http://{base}"
    return base


def _env_file_values() -> dict[str, str]:
    """``KEY=VALUE`` pairs of ``$CANARY_ENV_FILE`` / ``~/.canary/env``; ``{}`` if unreadable.

    Parsed as ``scripts/canaryctl.py``'s ``_load_env_file`` does (blank lines,
    ``#`` comments, a leading ``export``, one pair of quotes), minus its
    permissions warning. ``tests/test_daemon_http_token.py`` feeds both the
    same files.
    """
    override = os.environ.get("CANARY_ENV_FILE")
    env_file = Path(override).expanduser() if override else Path.home() / ".canary" / "env"
    try:
        text = env_file.read_text()
    except (OSError, UnicodeDecodeError, RuntimeError):
        return {}
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def resolve_token(path: Path | None = None) -> str | None:
    """The control token, in the order ``scripts/canaryctl.py`` uses.

    1. ``$CANARY_CONTROL_TOKEN``, then ``$CANARY_TOKEN`` (the legacy alias);
    2. the same two names in ``$CANARY_ENV_FILE`` (default ``~/.canary/env``);
    3. the token file: ``path``, else ``$CANARY_CONTROL_TOKEN_FILE``, else
       the Pi's ``/etc/canary/control.token``.

    A blank value at any tier falls through to the next. R30.13: ``canaryctl``
    honored the file override, the alias and the env file and this did not, so
    two tools could authenticate differently against one Pi;
    ``tests/test_daemon_http_token.py`` pins the whole table.
    """
    names = (TOKEN_ENV, "CANARY_TOKEN")
    for name in names:
        token = (os.environ.get(name) or "").strip()
        if token:
            return token
    file_values = _env_file_values()
    for name in names:
        token = file_values.get(name, "").strip()
        if token:
            return token
    token_file = path or Path(os.environ.get(TOKEN_FILE_ENV) or DEFAULT_TOKEN_PATH)
    try:
        return token_file.read_text().strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def build_request(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    data: bytes | None = None,
    content_type: str | None = None,
    accept: str | None = None,
) -> urllib.request.Request:
    """A request carrying ``Authorization: Bearer <token>`` when there is a token."""
    request = urllib.request.Request(url, data=data, method=method)
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    if content_type:
        request.add_header("Content-Type", content_type)
    if accept:
        request.add_header("Accept", accept)
    return request


def open_url(
    url: str,
    *,
    timeout: float,
    method: str = "GET",
    token: str | None = None,
    data: bytes | None = None,
    content_type: str | None = None,
    accept: str | None = None,
) -> Any:
    """``urlopen`` of :func:`build_request`; use as ``with open_url(...) as response``.

    ``urllib.error.HTTPError`` / ``URLError`` / ``OSError`` propagate: each
    caller decides what an unreachable or refusing daemon means.
    """
    request = build_request(
        url, method=method, token=token, data=data, content_type=content_type, accept=accept
    )
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 - http(s) daemon URL


__all__ = [
    "DEFAULT_DAEMON_URL",
    "DEFAULT_TOKEN_PATH",
    "TOKEN_ENV",
    "TOKEN_FILE_ENV",
    "base_url",
    "build_request",
    "open_url",
    "resolve_token",
]
