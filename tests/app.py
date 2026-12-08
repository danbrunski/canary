"""One way to build the dashboard app a route test drives (R30.8).

Fifty-six test files called ``create_app(`` 155 times, 84 of them with a literal
``control_token="secret"``, fifteen kept their own ``_auth()`` returning
``{"Authorization": "Bearer secret"}`` and thirty more spelled that header out.
:func:`make_app_client` is the shape most of them shared -- an isolated config, an
``anomalies`` directory under ``tmp_path`` and the control token -- and
:func:`auth_headers` is the header that token opens (R30.8)::

    client = make_app_client(tmp_path, feedback_store=store)
    client.post("/feedback", json=body, headers=auth_headers())

A test whose token is not the default passes it to both, so the two cannot
disagree::

    client = make_app_client(tmp_path, token="s3cret")
    client.get("/control/status", headers=auth_headers("s3cret"))
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src.config import CanaryConfig
from src.dashboard.api import create_app
from tests.configs import isolated_config

#: The control token the route tests share. ``create_app(control_token=...)`` and
#: ``Authorization: Bearer ...`` must carry the same one.
TOKEN = "secret"


def auth_headers(token: str = TOKEN) -> dict[str, str]:
    """The ``Authorization`` header for control token ``token``."""
    return {"Authorization": f"Bearer {token}"}


def make_app_client(
    tmp_path: Path,
    *,
    token: str | None = TOKEN,
    config: CanaryConfig | None = None,
    anomalies_dir: Path | None = None,
    **app_kwargs: Any,
) -> TestClient:
    """A ``TestClient`` over ``create_app(config, ...)``.

    - ``config`` defaults to :func:`tests.configs.isolated_config` over
      ``tmp_path``, so the app cannot write into the repo; pass one for a test
      that needs the example YAML or specific paths.
    - ``anomalies_dir`` defaults to ``tmp_path / "anomalies"`` and is created.
    - ``token`` is the control token (``None`` leaves the control routes
      unauthenticated, ``create_app``'s default).
    - everything else (``capture_controller=``, ``feedback_store=``,
      ``ups_status_path=`` ...) goes to ``create_app`` unchanged. The app the
      client serves is ``client.app``.
    """
    if config is None:
        config = isolated_config(tmp_path)
    if anomalies_dir is None:
        anomalies_dir = tmp_path / "anomalies"
    anomalies_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(config, anomalies_dir=anomalies_dir, control_token=token, **app_kwargs)
    return TestClient(app)
