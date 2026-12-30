"""Which library image an ECU flash names as the way back (``backup_for``).

A flash warns when there is none and goes ahead (operator, 2026-12-29), so what
matters here is that an image which could not bring the ECU back is never named.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.analysis.rom_map import load_rom_map
from src.control.rom_library import RomLibrary
from tests.ecu_flash_builders import populated_image, stamp_checksums
from tests.rom_fixtures import PROFILE

ECU = load_rom_map(PROFILE).calibration_ids[0]


def _image(mark: int, *, ecu: str = ECU) -> bytes:
    """A valid image of ``ecu``; ``mark`` makes its bytes its own."""
    at = load_rom_map(PROFILE).calibration_id.offset
    image = populated_image()
    image[at : at + len(ecu)] = ecu.encode()
    image[0x40000] = mark
    return stamp_checksums(bytes(image))


@pytest.fixture
def library(tmp_path: Path) -> RomLibrary:
    return RomLibrary(tmp_path / "roms", profile_dir=PROFILE, registry=lambda: None)


def _add(library: RomLibrary, image: bytes, *, read: bool = False) -> str:
    entry, _new = library.add_image(image, source="ecu_read" if read else "upload_plain")
    return str(entry["sha256"])


def test_an_empty_library_has_none(library: RomLibrary) -> None:
    assert library.backup_for(ECU, None) is None


def test_a_read_from_an_ecu_comes_before_a_newer_upload(library: RomLibrary) -> None:
    read = _add(library, _image(1), read=True)
    _add(library, _image(2))
    found = library.backup_for(ECU, None)
    assert found is not None and found["sha256"] == read and found["read_from_ecu"] is True


def test_the_newest_upload_serves_when_nothing_was_read(library: RomLibrary) -> None:
    _add(library, _image(1))
    newest = _add(library, _image(2))
    found = library.backup_for(ECU, None)
    assert found is not None and found["sha256"] == newest and found["read_from_ecu"] is False


def test_what_the_ecu_last_held_comes_before_anything_newer(library: RomLibrary) -> None:
    """Every CANary ROM reports one id: a tune made after the flash is not the way back."""
    first, last = _add(library, _image(1)), _add(library, _image(2))
    _add(library, _image(3), read=True)
    _add(library, _image(4))
    for held, writing, expected in (
        ([last, first], None, last),
        ([last, first], last, first),
        (["f" * 64, first], None, first),
    ):
        found = library.backup_for(ECU, writing, held=held)
        assert found is not None and found["sha256"] == expected


def test_the_image_about_to_be_written_is_not_the_way_back_from_itself(library: RomLibrary) -> None:
    only = _add(library, _image(1), read=True)
    assert library.backup_for(ECU, only) is None


def test_an_image_of_another_calibration_is_not_one(library: RomLibrary) -> None:
    _add(library, _image(1, ecu="9" * len(ECU)), read=True)
    assert library.backup_for(ECU, None) is None


@pytest.mark.parametrize("damage", ["changed", "truncated"])
def test_a_damaged_file_is_not_one(library: RomLibrary, damage: str) -> None:
    sha = _add(library, _image(1), read=True)
    path = library.root / f"{sha}.bin"
    data = bytearray(path.read_bytes())
    if damage == "changed":
        # Two words swapped: the checksum words still hold, the sha256 does not.
        data[0x40000:0x40004], data[0xA000:0xA004] = data[0xA000:0xA004], data[0x40000:0x40004]
        path.write_bytes(data)
    else:
        path.write_bytes(data[: len(data) // 2])
    assert library.backup_for(ECU, None) is None


def test_an_image_whose_checksum_words_do_not_hold_is_not_one(library: RomLibrary) -> None:
    broken = bytearray(_image(1))
    broken[0x40001] ^= 0x01
    _add(library, bytes(broken), read=True)
    assert library.backup_for(ECU, None) is None
