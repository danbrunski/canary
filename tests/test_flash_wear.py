"""W10 step D: the erase-cycle ledger and the bootloader-entry provider.

The wear budget was a number in a memory note and a paragraph in a skunkworks
doc. These tests exist because that is the shape of constraint this project has
repeatedly learned nobody is stopped by: here it refuses.
"""

from __future__ import annotations

import sys
import types
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from src.config import EcuFlashConfig
from src.control.ecu_flash_entry import EntryProviderError, load_entry_provider
from src.control.flash_wear import (
    WARN_FRACTION,
    FlashWearExhaustedError,
    FlashWearLedger,
    FlashWearUnreadableError,
)
from tests.configs import daemon_test_config

IMAGE = "c" * 64


def _ledger(tmp_path: Path, budget: int | None = 100) -> FlashWearLedger:
    return FlashWearLedger(tmp_path / "erase_cycles.json", budget=budget)


# --- the ledger -------------------------------------------------------------


def test_a_fresh_ledger_knows_nothing_and_refuses_nothing(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    ledger.check([8, 15])  # does not raise
    assert ledger.wear(8).total == 0
    assert ledger.snapshot()["sectors"] == []


def test_each_erase_is_counted_against_its_own_sector(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    for _ in range(3):
        ledger.record_erase(8, image_sha256=IMAGE)
    ledger.record_erase(15, image_sha256=IMAGE)
    assert ledger.wear(8).total == 3
    assert ledger.wear(15).total == 1
    assert ledger.wear(9).total == 0


def test_the_budget_refuses_and_names_the_sector(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path, budget=3)
    for _ in range(3):
        ledger.record_erase(8, image_sha256=IMAGE)
    ledger.check([15])  # a different sector is still fine
    with pytest.raises(FlashWearExhaustedError, match="sector 8 has been erased 3 times"):
        ledger.check([8, 15])


def test_a_null_budget_keeps_the_ledger_without_ever_refusing(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path, budget=None)
    for _ in range(500):
        ledger.record_erase(8, image_sha256=IMAGE)
    ledger.check([8])
    wear = ledger.wear(8)
    assert wear.total == 500
    assert wear.exhausted is False
    assert wear.remaining is None


def test_worn_is_reported_before_exhausted(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path, budget=10)
    for _ in range(int(WARN_FRACTION * 10)):
        ledger.record_erase(8, image_sha256=IMAGE)
    wear = ledger.wear(8)
    assert (wear.worn, wear.exhausted) == (True, False)
    ledger.check([8])  # worn is not a refusal: the operator decides


def test_the_seed_is_a_lower_bound_that_never_decreases(tmp_path: Path) -> None:
    # Flashes made before the ledger existed still spent cycles, and the tune
    # history does not record every factory or UpRev flash. A revision file
    # that loses an entry must not hand back cycles that were really spent.
    ledger = _ledger(tmp_path)
    ledger.seed_from_revisions(sectors=[8, 15], flashes=20)
    assert ledger.wear(8).seeded == 20
    ledger.seed_from_revisions(sectors=[8, 15], flashes=3)
    assert ledger.wear(8).seeded == 20
    ledger.seed_from_revisions(sectors=[8, 15], flashes=24)
    assert ledger.wear(8).seeded == 24


def test_a_noted_revision_survives_a_reload(tmp_path: Path) -> None:
    _ledger(tmp_path).note_revision("tune-1")
    ledger = _ledger(tmp_path)
    ledger.note_revision("tune-1")
    assert ledger.noted_revisions() == {"tune-1"}


def test_seeded_and_observed_are_added_but_reported_apart(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path, budget=25)
    ledger.seed_from_revisions(sectors=[8], flashes=20)
    ledger.record_erase(8, image_sha256=IMAGE)
    wear = ledger.wear(8)
    assert (wear.seeded, wear.observed, wear.total, wear.remaining) == (20, 1, 21, 4)


def test_the_snapshot_says_its_counts_are_a_lower_bound(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    ledger.seed_from_revisions(sectors=[8], flashes=20)
    assert "lower bound" in ledger.snapshot()["note"]


@pytest.mark.parametrize(
    "content",
    [
        "{ not json",
        "[]",
        '{"observed": [1, 2]}',
        '{"observed": {"8": "many"}}',
        '{"observed": {"8": -4}}',
        '{"seeded": {"eight": 4}}',
        '{"events": {}}',
        '{"revisions": "none"}',
    ],
)
def test_a_damaged_ledger_is_refused_and_never_written_over(tmp_path: Path, content: str) -> None:
    """Until 2026-12-29 it read as zero erases, which handed every sector its
    whole budget back, and the next erase replaced what was left of the count."""
    path = tmp_path / "erase_cycles.json"
    path.write_text(content)
    ledger = FlashWearLedger(path, budget=100)
    uses: list[Callable[[], object]] = [
        lambda: ledger.wear(8),
        ledger.snapshot,
        lambda: ledger.check([8]),
        lambda: ledger.exhausted([8]),
        lambda: ledger.record_erase(8, image_sha256=IMAGE),
        lambda: ledger.note_revision("rev-1"),
        ledger.noted_revisions,
        lambda: ledger.seed_from_revisions(sectors=[8], flashes=5),
    ]
    for use in uses:
        with pytest.raises(FlashWearUnreadableError, match="erase_cycles.json"):
            use()
    assert path.read_text() == content


def test_a_ledger_that_cannot_be_opened_is_not_an_empty_one(tmp_path: Path) -> None:
    path = tmp_path / "erase_cycles.json"
    path.mkdir()
    with pytest.raises(FlashWearUnreadableError, match="move it aside"):
        FlashWearLedger(path).snapshot()


def test_events_carry_the_image_and_the_time(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    when = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    ledger.record_erase(8, image_sha256=IMAGE, when=when)
    event = ledger.snapshot()["events"][-1]
    assert event == {"sector": 8, "image_sha256": IMAGE, "at": when.isoformat()}


# --- the entry provider -----------------------------------------------------


def test_no_provider_configured_is_not_an_error(tmp_path: Path) -> None:
    config = daemon_test_config(tmp_path)
    assert load_entry_provider(EcuFlashConfig(), config) is None


def test_a_provider_that_does_not_import_is_named_not_swallowed(tmp_path: Path) -> None:
    # Silently reporting "this install cannot flash" would hide a typo in the
    # one field that decides whether flashing is possible at all.
    config = daemon_test_config(tmp_path)
    kernel = tmp_path / "k.bin"
    kernel.write_bytes(b"x")
    import hashlib

    flash = EcuFlashConfig(
        kernel_path=kernel,
        kernel_sha256=hashlib.sha256(b"x").hexdigest(),
        entry_provider="canary_rw_does_not_exist:build",
    )
    with pytest.raises(EntryProviderError, match="does not import"):
        load_entry_provider(flash, config)


@pytest.fixture
def _provider_module() -> Any:
    module = types.ModuleType("canary_rw_fake")
    sys.modules["canary_rw_fake"] = module
    yield module
    del sys.modules["canary_rw_fake"]


def _flash(tmp_path: Path, attribute: str) -> EcuFlashConfig:
    import hashlib

    kernel = tmp_path / "k.bin"
    kernel.write_bytes(b"x")
    return EcuFlashConfig(
        kernel_path=kernel,
        kernel_sha256=hashlib.sha256(b"x").hexdigest(),
        entry_provider=f"canary_rw_fake:{attribute}",
    )


def test_a_provider_factory_is_called_with_the_config(
    tmp_path: Path, _provider_module: Any
) -> None:
    seen: list[object] = []

    def build(config: object) -> object:
        seen.append(config)
        return lambda transport, kernel_bytes: "link"

    _provider_module.build = build
    config = daemon_test_config(tmp_path)
    bring_up = load_entry_provider(_flash(tmp_path, "build"), config)
    assert bring_up is not None
    assert seen == [config]
    assert bring_up("kline", b"kernel") == "link"  # type: ignore[comparison-overlap]


def test_a_missing_attribute_is_named(tmp_path: Path, _provider_module: Any) -> None:
    with pytest.raises(EntryProviderError, match="no such attribute"):
        load_entry_provider(_flash(tmp_path, "absent"), daemon_test_config(tmp_path))


def test_a_factory_that_raises_is_one_refusal(tmp_path: Path, _provider_module: Any) -> None:
    def build(config: object) -> object:
        raise KeyError("no keyset")

    _provider_module.build = build
    with pytest.raises(EntryProviderError, match="raised KeyError"):
        load_entry_provider(_flash(tmp_path, "build"), daemon_test_config(tmp_path))


def test_a_factory_returning_a_non_callable_is_refused(
    tmp_path: Path, _provider_module: Any
) -> None:
    _provider_module.build = lambda config: "not callable"
    with pytest.raises(EntryProviderError, match="not a\n?\\s*callable|not a callable"):
        load_entry_provider(_flash(tmp_path, "build"), daemon_test_config(tmp_path))


# --- config pairing ---------------------------------------------------------


def test_an_entry_provider_without_a_kernel_is_refused() -> None:
    with pytest.raises(ValueError, match="no kernel_path"):
        EcuFlashConfig(entry_provider="x:y")


def test_an_entry_provider_must_name_a_callable_not_just_a_module(tmp_path: Path) -> None:
    import hashlib

    kernel = tmp_path / "k.bin"
    kernel.write_bytes(b"x")
    with pytest.raises(ValueError, match="module.path:callable"):
        EcuFlashConfig(
            kernel_path=kernel,
            kernel_sha256=hashlib.sha256(b"x").hexdigest(),
            entry_provider="canary_rw",
        )


def test_can_enter_needs_both_the_kernel_and_the_provider(tmp_path: Path) -> None:
    import hashlib

    kernel = tmp_path / "k.bin"
    kernel.write_bytes(b"x")
    sha = hashlib.sha256(b"x").hexdigest()
    assert EcuFlashConfig().can_enter is False
    assert EcuFlashConfig(kernel_path=kernel, kernel_sha256=sha).can_enter is False
    assert (
        EcuFlashConfig(
            kernel_path=kernel, kernel_sha256=sha, entry_provider="canary_rw:build"
        ).can_enter
        is True
    )
