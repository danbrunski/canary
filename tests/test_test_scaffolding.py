"""The shared test scaffolding of R30.8: the ``repo_root`` and ``example_config``
fixtures (``tests/conftest.py``) and ``tests/app.py``'s ``make_app_client`` /
``auth_headers``.

Sixty test files had defined their own example-config path, 171 had recomputed the
repo root from ``Path(__file__)``, 16 had kept their own ``_auth()``; these pin what
they now share, so a change to the helper cannot quietly change 200 files.
"""

from __future__ import annotations

from pathlib import Path

from src.config import CanaryConfig
from src.paths import REPO_ROOT
from tests import configs
from tests.app import TOKEN, auth_headers, make_app_client

#: A control route that answers 401 without the token (``tests/test_control_trends_route.py``).
CONTROL_ROUTE = "/control/trends"


def test_the_repo_root_fixture_is_the_checkout(repo_root: Path) -> None:
    assert repo_root == REPO_ROOT
    assert (repo_root / "canary.example.yaml").is_file()
    assert (repo_root / "tests").samefile(Path(__file__).parent)


def test_example_yaml_is_the_checkouts_example_config() -> None:
    assert configs.EXAMPLE_YAML.parent == REPO_ROOT
    assert configs.EXAMPLE_YAML.name == "canary.example.yaml"
    assert configs.EXAMPLE_YAML.is_absolute()


def test_the_example_config_fixture_is_the_example_with_profiles_off(
    example_config: CanaryConfig,
) -> None:
    assert isinstance(example_config, CanaryConfig)
    assert example_config.profiles.enabled is False
    # Everything else is the example's own.
    loaded = CanaryConfig.from_yaml(configs.EXAMPLE_YAML)
    assert example_config.vehicle == loaded.vehicle
    assert example_config.collection == loaded.collection


def test_the_example_config_fixture_is_fresh_per_test(example_config: CanaryConfig) -> None:
    """A test may mutate what it is given; nothing it does reaches the next test."""
    assert example_config is not configs.example_config()
    example_config.collection.obd_poll_rate_hz = 123.0
    assert configs.example_config().collection.obd_poll_rate_hz != 123.0


def test_auth_headers_carry_the_default_token_unless_told_otherwise() -> None:
    assert auth_headers() == {"Authorization": f"Bearer {TOKEN}"}
    assert auth_headers("s3cret") == {"Authorization": "Bearer s3cret"}
    assert auth_headers() is not auth_headers()  # a test may add a header to its own copy


def test_make_app_client_serves_control_routes_behind_the_default_token(tmp_path: Path) -> None:
    client = make_app_client(tmp_path)
    assert client.get(CONTROL_ROUTE).status_code == 401
    assert client.get(CONTROL_ROUTE, headers=auth_headers("wrong")).status_code == 401
    assert client.get(CONTROL_ROUTE, headers=auth_headers()).status_code == 200


def test_make_app_client_token_is_the_one_the_headers_must_carry(tmp_path: Path) -> None:
    client = make_app_client(tmp_path, token="s3cret")
    assert client.get(CONTROL_ROUTE, headers=auth_headers()).status_code == 401
    assert client.get(CONTROL_ROUTE, headers=auth_headers("s3cret")).status_code == 200


def test_make_app_client_isolates_the_app_under_tmp_path_and_makes_the_anomalies_dir(
    tmp_path: Path,
) -> None:
    client = make_app_client(tmp_path)
    assert (tmp_path / "anomalies").is_dir()
    assert client.app.state.app_context.config.collection.storage_path == tmp_path / "storage"  # type: ignore[attr-defined]


def test_make_app_client_takes_a_config_and_an_anomalies_dir_and_passes_the_rest_on(
    tmp_path: Path,
) -> None:
    config = configs.isolated_config(tmp_path, storage=tmp_path / "elsewhere")
    anomalies = tmp_path / "events" / "here"
    ups_status = tmp_path / "ups_status"
    client = make_app_client(
        tmp_path, config=config, anomalies_dir=anomalies, ups_status_path=ups_status
    )
    assert anomalies.is_dir()
    assert not (tmp_path / "anomalies").exists()
    context = client.app.state.app_context  # type: ignore[attr-defined]
    assert context.config is config
    assert context.ups_status_path == ups_status
