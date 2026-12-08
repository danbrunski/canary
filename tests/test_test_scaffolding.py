"""The shared test scaffolding of R30.8 and R30.9: the ``repo_root`` and
``example_config`` fixtures (``tests/conftest.py``), ``tests/app.py``'s
``make_app_client`` / ``auth_headers``, and the fakes and builders of
``tests/fakes.py`` and ``tests/builders.py``.

Sixty test files had defined their own example-config path, 171 had recomputed the
repo root from ``Path(__file__)``, 16 had kept their own ``_auth()``, 13 their own fake
clock and 19 their own ``_write_session``; these pin what they now share, so a change to
the helper cannot quietly change 200 files.
"""

from __future__ import annotations

import socket
from pathlib import Path

import httpx
import pandas as pd
import pytest

from src.analysis.did_scan import BatchRead, sweep_dids_batched
from src.config import CanaryConfig
from src.mcp_server.client import DaemonClient, DaemonError
from src.paths import REPO_ROOT
from src.validation import scripted_ecu
from tests import capture_round_fakes, configs
from tests.app import TOKEN, auth_headers, make_app_client
from tests.builders import (
    IDLE_CHANNELS,
    OBD_CYCLE,
    write_obd_session,
    write_session,
)
from tests.fakes import FakeClock, FakeMode22Transport, FakeSingleReadTransport, SteppingClock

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


# ---------------------------------------------------------------------------
# R30.9: the fake clocks
# ---------------------------------------------------------------------------


def test_the_fake_clock_is_the_validation_clock_with_the_shapes_tests_inject() -> None:
    """One clock: the validation harness's, extended, and the one the capture tests import."""
    assert issubclass(FakeClock, scripted_ecu.FakeClock)
    assert capture_round_fakes.FakeClock is FakeClock
    clock = FakeClock(monotonic=100.0, wall=5_000.0)
    assert clock() == clock.monotonic() == clock.perf_counter() == clock.now == 100.0
    assert clock.time() == 5_000.0
    clock.advance(2.5)
    assert (clock.now, clock.time()) == (102.5, 5_002.5)  # advance moves both clocks
    clock.now += 1.0
    assert (clock(), clock.time()) == (103.5, 5_002.5)  # a direct write moves the monotonic one
    with pytest.raises(ValueError, match="only runs forward"):
        clock.advance(-1.0)


async def test_the_fake_clocks_async_sleep_advances_and_can_oversleep() -> None:
    clock = FakeClock(monotonic=0.0)
    await clock.asleep(1.0)
    assert clock.now == 1.0
    clock.oversleep = 0.05  # a scheduler that wakes late
    await clock.asleep(1.0)
    assert clock.now == pytest.approx(2.05)
    clock.sleep(1.0)  # the synchronous twin is the validation clock's own
    assert clock.now == pytest.approx(3.05)


def test_the_stepping_clock_moves_on_every_read_and_its_wall_clock_follows() -> None:
    clock = SteppingClock(step=0.5, wall=1_800_000_000.0)
    assert [clock.monotonic() for _ in range(3)] == [0.5, 1.0, 1.5]
    assert clock.time() == 1_800_000_001.5
    assert clock.now == 1.5  # reading ``now`` is not a read of the clock
    assert clock() == 2.0


# ---------------------------------------------------------------------------
# R30.9: the Mode 22 transports
# ---------------------------------------------------------------------------

WIDTHS = {0x1101: 1, 0x1201: 2, 0x1202: 1}
VALUES = {0x1101: b"\x01", 0x1201: b"\x0a\x1b", 0x1202: b"\x7f"}


def _width(did: int) -> int | None:
    return WIDTHS.get(did)


def test_a_transport_with_no_batching_has_no_read_dids_at_all() -> None:
    """``sweep_dids_batched`` reads ``getattr(transport, "read_dids", None)``: a bare transport
    that merely refused batches would be a different thing from one that cannot make them."""
    assert not hasattr(FakeSingleReadTransport(VALUES), "read_dids")
    assert hasattr(FakeMode22Transport(VALUES), "read_dids")
    assert issubclass(FakeMode22Transport, FakeSingleReadTransport)


def test_a_batch_answers_every_did_it_holds_through_the_production_splitter() -> None:
    transport = FakeMode22Transport(VALUES)
    result = transport.read_dids([0x1101, 0x1201, 0x1202], _width)
    assert result == BatchRead(readings=VALUES, clean=True)
    # A width the caller got wrong desyncs the walk, as it does on the bus.
    wrong = transport.read_dids([0x1101, 0x1201, 0x1202], lambda did: 2 if did == 0x1101 else 1)
    assert wrong.readings != VALUES
    assert transport.batch_calls == [[0x1101, 0x1201, 0x1202]] * 2


def test_a_dropped_did_is_a_gap_in_the_batch_but_answers_on_its_own() -> None:
    """The partial response the sweep must re-read: absent from the batch, present singly."""
    transport = FakeMode22Transport(VALUES, drop_from_batch={0x1201})
    result = transport.read_dids([0x1101, 0x1201, 0x1202], _width)
    assert 0x1201 not in result.readings
    assert result.readings == {0x1101: b"\x01", 0x1202: b"\x7f"}
    assert result.rejected is False
    assert transport.read_did(0x1201) == VALUES[0x1201]
    assert transport.single_calls == [0x1201]
    # A DID the transport does not hold is a gap too, and does not answer singly either.
    absent = FakeMode22Transport({0x1101: b"\x01"}).read_dids([0x1101, 0x1201], _width)
    assert absent.readings == {0x1101: b"\x01"}


def test_the_sweep_gets_a_dropped_value_only_by_re_reading_it() -> None:
    """What the gap models is the reason the fake exists: the value is not in the batch."""
    transport = FakeMode22Transport(VALUES, drop_from_batch={0x1201})
    snapshot = sweep_dids_batched(transport, list(WIDTHS), _width, batch_size=3)
    assert snapshot.values == VALUES
    assert transport.single_calls == [0x1201]
    assert snapshot.batched_reads == 2


def test_batches_are_refused_outright_or_after_a_number_of_them() -> None:
    refusing = FakeMode22Transport(VALUES, reject_batches=True, reject_nrc=0x12)
    assert refusing.read_dids([0x1101, 0x1201], _width) == BatchRead(
        readings={}, clean=False, rejected=True, negative_response_code=0x12
    )
    silent = FakeMode22Transport(VALUES, reject_batches=True, reject_nrc=None)
    assert silent.read_dids([0x1101], _width).negative_response_code is None
    lapsing = FakeMode22Transport(VALUES, reject_after=1)
    assert lapsing.read_dids([0x1101], _width).rejected is False
    assert lapsing.read_dids([0x1101], _width).rejected is True
    assert FakeMode22Transport({}).read_dids([0x1101], _width) == BatchRead({}, clean=False)


# ---------------------------------------------------------------------------
# R30.9: the session writer
# ---------------------------------------------------------------------------


def _read(session: Path) -> pd.DataFrame:
    return pd.concat([pd.read_parquet(f) for f in sorted(session.glob("telemetry-*.parquet"))])


def test_write_session_writes_n_rows_a_second_apart_for_every_channel(tmp_path: Path) -> None:
    session = write_session(
        tmp_path,
        "2026-05-20T120000",
        {"RPM": (lambda i: 800.0 + i, "rpm"), "SPEED": (35.0, "km/h")},
        n=5,
        start=1_780_000_000.0,
    )
    assert session == tmp_path / "2026-05-20T120000"
    frame = _read(session)
    assert len(frame) == 10
    assert set(frame["source"]) == {"obd"}
    rpm = frame[frame["channel"] == "RPM"].sort_values("timestamp")
    assert list(rpm["value_number"]) == [800.0, 801.0, 802.0, 803.0, 804.0]
    assert set(rpm["unit"]) == {"rpm"}
    seconds = rpm["timestamp"].map(pd.Timestamp.timestamp)
    assert list(seconds - 1_780_000_000.0) == [0.0, 1.0, 2.0, 3.0, 4.0]
    assert set(frame[frame["channel"] == "SPEED"]["value_number"]) == {35.0}


def test_write_session_with_no_arguments_is_the_idle_session_the_classifier_tests_share(
    tmp_path: Path,
) -> None:
    session = write_session(tmp_path)
    assert session.name == "2026-05-20T120000"
    frame = _read(session)
    assert set(frame["channel"]) == set(IDLE_CHANNELS)
    assert len(frame) == 60 * len(IDLE_CHANNELS)
    assert frame["timestamp"].min() == pd.Timestamp(1_779_300_000.0, unit="s", tz="UTC")


def test_write_session_refuses_a_session_with_nothing_in_it(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least one row"):
        write_session(tmp_path, n=0)
    with pytest.raises(ValueError, match="at least one row"):
        write_session(tmp_path, channels={})


def test_write_obd_session_is_the_wobbling_three_channel_table(tmp_path: Path) -> None:
    session = write_obd_session(tmp_path, "s", rows=8, start_epoch=1_778_500_000.0)
    frame = _read(session)
    assert set(frame["channel"]) == set(OBD_CYCLE)
    rpm = frame[frame["channel"] == "RPM"].sort_values("timestamp")["value_number"]
    assert list(rpm) == [780.0, 781.0, 782.0, 783.0] * 2


# ---------------------------------------------------------------------------
# R30.9: DaemonClient's transport
# ---------------------------------------------------------------------------


async def test_a_daemon_client_given_a_transport_talks_through_it_with_its_own_headers() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    async with DaemonClient("http://daemon/", "tok", transport=httpx.MockTransport(handler)) as c:
        assert await c.get_json("/status") == {"ok": True}
    assert str(seen[0].url) == "http://daemon/status"
    assert seen[0].headers["authorization"] == "Bearer tok"


async def test_a_daemon_client_with_no_transport_uses_the_network() -> None:
    """The default is httpx's own pool: nothing in production passes a transport."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        refused = f"http://127.0.0.1:{sock.getsockname()[1]}"  # closed again on exit
    async with DaemonClient(refused, timeout=2.0) as client:
        with pytest.raises(DaemonError):
            await client.get_json("/status")
