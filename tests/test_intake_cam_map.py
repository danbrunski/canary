"""The intake cam's target maps, as Nissan's own code reads them (W12.F1).

The factory routines run in the interpreter on the operator's ROM, so these need it."""

from __future__ import annotations

import pytest

from src.analysis.rom_map import RomMap, Table, load_rom_map
from src.paths import DATA_DIR
from tests.rom_fixtures import bench_conversion_tune
from tests.sh2_interpreter import Sh2

LOOK_UP, PICK = 0x0C5684, 0x0C5878
RPM_50, LOAD_X, COOLANT = 0xFFFF11CA, 0xFFFF103E, 0xFFFF1079
WARM, COLD, TARGET = 0xFFFF1ECC, 0xFFFF1ED0, 0xFFFF2700


@pytest.fixture(scope="module")
def rom_map() -> RomMap:
    return load_rom_map(DATA_DIR / "nissan-xterra-2008")


@pytest.fixture(scope="module")
def rom() -> bytes:
    image = bench_conversion_tune()
    if image is None:
        pytest.skip("the operator's ROM images are not on this machine")
    return image


def _numbered(rom: bytes, table: Table) -> bytes:
    """The ROM with this table's cells numbered in storage order."""
    image = bytearray(rom)
    assert table.offset is not None
    image[table.offset : table.offset + table.size] = bytes(range(table.size))
    return bytes(image)


def _axis(rom_map: RomMap, table_id: str | None) -> tuple[int, int]:
    assert table_id is not None
    axis = rom_map.table(table_id)
    assert axis.offset is not None
    return axis.offset, axis.size


def _looked_up(image: bytes, rpm: int, load: int, **flags: int) -> Sh2:
    cpu = Sh2(image)
    cpu.store(RPM_50, 1, rpm)
    cpu.store(LOAD_X, 1, load)
    for name, value in flags.items():
        cpu.store(int(name[1:], 16), 1, value)
    cpu.call(LOOK_UP)
    return cpu


@pytest.mark.parametrize(
    ("table_id", "answer"), [("intake_cam_target", WARM), ("intake_cam_target_cold", COLD)]
)
def test_rows_are_rpm_and_columns_are_load(
    rom: bytes, rom_map: RomMap, table_id: str, answer: int
) -> None:
    table = rom_map.table(table_id)
    image = _numbered(rom, table)
    assert table.axes is not None
    rows, n_rows = _axis(rom_map, table.axes.rows)
    cols, n_cols = _axis(rom_map, table.axes.cols)
    assert (n_rows, n_cols) == (table.rows, table.cols)
    for row in range(table.rows):
        for col in range(table.cols):
            cpu = _looked_up(image, image[rows + row], image[cols + col])
            assert cpu.load(answer, 1) == row * table.cols + col


def test_full_pedal_takes_the_last_column_whatever_the_load(rom: bytes, rom_map: RomMap) -> None:
    image = _numbered(rom, rom_map.table("intake_cam_target"))
    assert _looked_up(image, 48, 56, _FFFF2841=1).load(WARM, 1) == 5 * 16 + 15
    assert _looked_up(image, 48, 56, _FFFF2841=0).load(WARM, 1) == 5 * 16 + 6


def test_high_det_takes_its_own_map_off_the_warm_target(rom: bytes, rom_map: RomMap) -> None:
    table = rom_map.table("intake_cam_high_det_retard")
    image = bytearray(rom)
    assert table.offset is not None and table.decode is not None
    plain = _looked_up(bytes(image), 72, 96).load(WARM, 1)
    image[table.offset : table.offset + 16] = bytes([138] * 16)
    held = _looked_up(bytes(image), 72, 96, _FFFF283F=0x40).load(WARM, 1)
    assert held - plain == -10
    assert table.decode.apply(138) == -5.0


def test_coolant_picks_the_cold_map_the_warm_one_or_a_blend(rom: bytes) -> None:
    def target(coolant: int) -> int:
        cpu = Sh2(rom)
        cpu.store(0xFFFF2844, 1, 0x08)  # the controller is on
        cpu.store(COOLANT, 1, coolant)
        cpu.store(WARM, 1, 198)
        cpu.store(COLD, 1, 148)
        cpu.call(PICK)
        return cpu.load(TARGET, 1)

    assert [target(c) for c in (90, 106, 108, 110, 140)] == [148, 148, 173, 198, 198]
