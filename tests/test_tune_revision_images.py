"""W08.2: plain-image hashes in the flash history, and never-flashed reference images."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.vehicle.tune_revisions import (
    ReferenceImage,
    RegistryConflictError,
    TuneRevision,
    TuneRevisionRegistry,
    load_tune_revisions,
    merge_tune_registries,
)
from tests.rom_fixtures import ECU_READ_20261004_SHA256, PROFILE

A = "a" * 64
B = "b" * 64
T0 = datetime(2026, 8, 1, tzinfo=UTC)


def test_shipped_registry_names_the_decoded_images() -> None:
    registry = load_tune_revisions(PROFILE / "tune_revisions.yaml")
    assert registry is not None
    assert registry.match_image(ECU_READ_20261004_SHA256) == ("ZS44A-20260920", None)
    assert registry.match_image(
        "e01cc0cb45d5beb879f82931be3054c79b7be3955220b3d93045deaabd23f18e"
    ) == ("ZS44A-k106", None)
    assert registry.match_image(
        "8201208033e0926b4f5f5d758f0f4efdfa2cef39e069d0dffae2d950683bc203"
    ) == (None, "ZS44A-uprev-base")
    assert registry.match_image(A) == (None, None)
    # A reference image is not a flash: sessions are never assigned to it.
    assert all(r.revision != "ZS44A-uprev-base" for r in registry.revisions)


def test_one_image_cannot_be_two_calibrations() -> None:
    with pytest.raises(ValidationError, match="one image cannot be two calibrations"):
        TuneRevisionRegistry(
            revisions=[TuneRevision(revision="r1", flashed_at=T0, image_sha256=A)],
            reference_images=[ReferenceImage(name="base", image_sha256=A)],
        )
    with pytest.raises(ValidationError, match="unique"):
        TuneRevisionRegistry(
            reference_images=[
                ReferenceImage(name="base", image_sha256=A),
                ReferenceImage(name="base", image_sha256=B),
            ]
        )


def test_merge_fills_image_hash_from_the_tracked_file() -> None:
    """An operational copy written before image_sha256 existed is not a conflict."""
    path = Path("x.yaml")
    operational = TuneRevisionRegistry(revisions=[TuneRevision(revision="r1", flashed_at=T0)])
    tracked = TuneRevisionRegistry(
        revisions=[TuneRevision(revision="r1", flashed_at=T0, image_sha256=A)],
        reference_images=[ReferenceImage(name="base", image_sha256=B)],
    )
    merged = merge_tune_registries(operational, path, tracked, path)
    assert merged is not None
    assert merged.revisions[0].image_sha256 == A
    assert merged.match_image(B) == (None, "base")


def test_merge_refuses_two_different_image_hashes() -> None:
    path = Path("x.yaml")
    operational = TuneRevisionRegistry(
        revisions=[TuneRevision(revision="r1", flashed_at=T0, image_sha256=B)]
    )
    tracked = TuneRevisionRegistry(
        revisions=[TuneRevision(revision="r1", flashed_at=T0, image_sha256=A)]
    )
    with pytest.raises(RegistryConflictError, match="image_sha256"):
        merge_tune_registries(operational, path, tracked, path)


@pytest.mark.parametrize(
    ("field", "value", "other"),
    [("k", 1.06, 1.05), ("rom_file", "a.bin", "b.bin"), ("rom_sha256", A, B)],
)
def test_a_flash_canary_recorded_itself_takes_what_the_tracked_file_adds(
    field: str, value: object, other: object
) -> None:
    """2027-01-01: the truck's Pi refused to start on an update, because its own record of
    the flash left K and the ROM file blank and the tracked one filled them in."""

    def registry(held: object) -> TuneRevisionRegistry:
        entry = TuneRevision.model_validate({"revision": "r1", "flashed_at": T0, field: held})
        return TuneRevisionRegistry(revisions=[entry])

    path = Path("x.yaml")
    for ours, theirs in ((None, value), (value, None)):
        merged = merge_tune_registries(registry(ours), path, registry(theirs), path)
        assert merged is not None and getattr(merged.revisions[0], field) == value
    with pytest.raises(RegistryConflictError, match=field):
        merge_tune_registries(registry(other), path, registry(value), path)


def test_merge_takes_the_tracked_fingerprint_and_refuses_two() -> None:
    """The Pi's own copy was written before fingerprints existed."""

    def registry(fingerprint: str | None) -> TuneRevisionRegistry:
        return TuneRevisionRegistry(
            revisions=[TuneRevision(revision="r1", flashed_at=T0, fingerprint=fingerprint)]
        )

    path = Path("x.yaml")
    merged = merge_tune_registries(registry(None), path, registry("aa" * 12), path)
    assert merged is not None and merged.revisions[0].fingerprint == "aa" * 12
    with pytest.raises(RegistryConflictError, match="fingerprint"):
        merge_tune_registries(registry("bb" * 12), path, registry("aa" * 12), path)


def test_the_newest_recorded_flash_carries_its_fingerprint() -> None:
    """Without it the daemon cannot tell the newest tune from one nobody recorded:
    ``scripts/tune_fingerprint.py <the .OsirisROM>`` prints the line to add."""
    registry = load_tune_revisions(PROFILE / "tune_revisions.yaml")
    assert registry is not None and registry.revisions[-1].fingerprint
    marks = [r.fingerprint for r in registry.revisions if r.fingerprint]
    assert len(marks) == len(set(marks)) >= 17


def test_append_flash_keeps_reference_images(tmp_path: Path) -> None:
    from src.control.calibration import append_flash
    from src.vehicle.profiles import active_registry
    from tests.configs import isolated_config

    config = isolated_config(tmp_path, daemon={"afr_calibration": PROFILE / "afr_calibration.yaml"})
    updated = append_flash(
        config, TuneRevision(revision="ZS44A-test-flash", flashed_at=datetime.now(UTC))
    )
    assert [r.name for r in updated.reference_images] == ["ZS44A-uprev-base"]
    registry = active_registry(config)
    assert registry is not None
    assert registry.match_image(ECU_READ_20261004_SHA256) == ("ZS44A-20260920", None)
    assert registry.revisions[-1].revision == "ZS44A-test-flash"
