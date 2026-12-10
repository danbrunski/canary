"""``-n auto`` caps the torch tier's workers (tests/conftest.py, T01.18) and sizes
the ``slow`` tier's from free memory (T01.36)."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from tests import conftest
from tests.conftest import (
    ML_TRAINING_MAX_WORKERS,
    SLOW_TIER_MIN_WORKERS,
    SLOW_TIER_WORKER_MB,
    selects_ml_training_tier,
    selects_slow_tier,
    slow_tier_workers,
)


@pytest.mark.parametrize("markexpr", ["ml_training", "ml_training or slow", "slow or ml_training"])
def test_the_torch_tier_on_its_own_is_capped(markexpr: str) -> None:
    assert selects_ml_training_tier(markexpr)


@pytest.mark.parametrize(
    "markexpr",
    [
        # The default addopts, the push gate's inner loop and the other tiers.
        "not integration and not ml_training",
        "not integration and not ml_training and not slow",
        "slow",
        "integration",
        # Everything: the torch tests are a sliver among light ones.
        "",
        "not integration",
    ],
)
def test_other_selections_keep_every_core(markexpr: str) -> None:
    assert not selects_ml_training_tier(markexpr)


@pytest.mark.parametrize(
    "markexpr", ["slow", "slow or ml_training", "not integration and not ml_training and slow"]
)
def test_the_slow_tier_on_its_own_is_sized_from_memory(markexpr: str) -> None:
    assert selects_slow_tier(markexpr)


@pytest.mark.parametrize(
    "markexpr",
    [
        # The default addopts and the push gate's selection run the slow tests
        # among thousands of light ones, as does everything.
        "not integration and not ml_training",
        "not integration and not ml_training and not slow",
        "",
        "not integration",
        "integration",
        "ml_training",
    ],
)
def test_runs_that_spread_the_slow_tests_among_light_ones_are_not_the_slow_tier(
    markexpr: str,
) -> None:
    assert not selects_slow_tier(markexpr)


@pytest.mark.parametrize(
    ("available_mb", "cores", "expected"),
    [
        (13_000, 12, 6),  # a quiet 16 GB laptop
        (60_000, 12, 12),  # memory for more than the cores: cores win
        (9_000, 12, 4),  # another session's gate holds a third of the box
        (439, 12, 2),  # the box already full: the floor, never zero or one
        (13_000, 1, 1),  # one core is one worker whatever the floor says
        (None, 12, 12),  # no /proc/meminfo: no cap rather than a wrong one
    ],
)
def test_the_slow_tier_gets_the_workers_free_memory_can_feed(
    available_mb: int | None, cores: int, expected: int
) -> None:
    assert slow_tier_workers(available_mb, cores) == expected
    assert SLOW_TIER_MIN_WORKERS == 2 and SLOW_TIER_WORKER_MB == 2000


def resolved(
    monkeypatch: pytest.MonkeyPatch, markexpr: str, *, cores: int = 12, available_mb: int = 13_000
) -> int | None:
    """What ``-n auto`` resolves to, on a machine of ``cores`` and ``available_mb``."""
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: set(range(cores)))
    monkeypatch.setattr(conftest, "available_memory_mb", lambda: available_mb)
    return conftest.pytest_xdist_auto_num_workers(
        SimpleNamespace(option=SimpleNamespace(markexpr=markexpr))  # type: ignore[arg-type]
    )


def test_what_auto_resolves_to_for_each_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    # xdist's own rule (every core) applies where the hook answers None.
    assert resolved(monkeypatch, "not integration and not ml_training") is None
    assert resolved(monkeypatch, "not integration and not ml_training and not slow") is None
    assert resolved(monkeypatch, "") is None
    assert resolved(monkeypatch, "slow") == 6
    assert resolved(monkeypatch, "slow", available_mb=9_000) == 4
    assert resolved(monkeypatch, "ml_training") == ML_TRAINING_MAX_WORKERS
    # Both caps hold when a run is both tiers.
    assert resolved(monkeypatch, "slow or ml_training", available_mb=3_000) == 2
    assert resolved(monkeypatch, "slow or ml_training") == ML_TRAINING_MAX_WORKERS


def test_an_explicit_worker_count_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    resolved(monkeypatch, "slow")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "12")
    config = SimpleNamespace(option=SimpleNamespace(markexpr="slow"))
    assert conftest.pytest_xdist_auto_num_workers(config) is None  # type: ignore[arg-type]
