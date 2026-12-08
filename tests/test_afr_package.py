"""``src.signals.afr`` is a package behind a re-exporting ``__init__`` (R26.5).

Every old ``from src.signals.afr import X`` keeps working, and ``X`` is the
object the owning module defines, not a copy. The modules inside the package
import their owner, never the facade (which would be a cycle).
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

from src.paths import REPO_ROOT
from src.signals import afr, fuel_cut

PACKAGE = REPO_ROOT / "src/signals/afr"

#: Owner of each re-exported name. ``__all__`` must be covered exactly, so a
#: name added to the facade has to say where it lives.
OWNERS: dict[str, str] = {
    **dict.fromkeys(
        (
            "BARO_GAIN_TERM",
            "DEFAULT_TARGET_LOAD_AXIS",
            "DEFAULT_TARGET_LOAD_AXIS_UNIT",
            "LAMBDA_BANK_BALANCE_AF_VOLTAGE",
            "LAMBDA_BANK_BALANCE_WIDEBAND",
            "AfSensorBaroGain",
            "AfrCalibration",
            "AxisEdgeClamp",
            "AxisOutOfRange",
            "EcmTable1D",
            "TargetAfrMap",
            "TargetMapProvenance",
            "VoltageAfrTransfer",
            "VoltageResidualSource",
            "VoltageTransferProvenance",
            "WidebandPairVerification",
            "load_afr_calibration",
        ),
        "src.signals.afr.calibration",
    ),
    **dict.fromkeys(("BARO_MISSING", "BARO_STALE", "BaroSamples"), "src.signals.afr.baro"),
    **dict.fromkeys(
        ("VoltageAfr", "voltage_route_refusal", "voltage_to_afr"), "src.signals.afr.transfer"
    ),
    **dict.fromkeys(
        (
            "AFR_ERROR_CHANNELS",
            "LOAD_AXIS_UNVERIFIED",
            "TARGET_AFR",
            "TARGET_AFR_CHANNELS",
            "TARGET_MAP_UNRECORDED",
            "TUNE_REVISION_UNKNOWN",
            "ChannelUnits",
            "LoadAxisUnavailableError",
            "TargetAfrLookup",
            "TargetRevisionRefusal",
            "load_axis_refusal",
            "target_afr",
            "target_afr_by_revision",
            "target_afr_refusal",
            "target_load_axis",
            "target_map_refusal",
        ),
        "src.signals.afr.target",
    ),
    **dict.fromkeys(
        ("FlashHistory", "NoFlashHistory", "RecordedClockFlashHistory"),
        "src.signals.afr.flash_history",
    ),
    "append_afr_channels": "src.signals.afr.frame",
    "COMMANDED_EQUIV_RATIO_COLUMN": "src.signals.fuel_cut",
    "fuel_cut_rows": "src.signals.fuel_cut",
}


def test_every_exported_name_has_a_declared_owner() -> None:
    assert sorted(afr.__all__) == sorted(OWNERS)


@pytest.mark.parametrize("name", sorted(OWNERS))
def test_a_reexport_is_the_owning_modules_object(name: str) -> None:
    owner = importlib.import_module(OWNERS[name])
    assert getattr(afr, name) is getattr(owner, name)


def test_a_class_reports_the_module_that_defines_it() -> None:
    """Pickles name a class by ``__module__``; the facade resolves the old name."""
    assert afr.AfrCalibration.__module__ == "src.signals.afr.calibration"
    assert afr.LoadAxisUnavailableError.__module__ == "src.signals.afr.target"
    assert afr.fuel_cut_rows is fuel_cut.fuel_cut_rows


def test_the_deleted_error_surface_stays_deleted() -> None:
    """Operator decision 2026-12-08: ``workbench._cells`` is the one surface."""
    assert not hasattr(afr, "afr_error_surface")


def _imported_modules(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
            if node.module == "src.signals":
                found.update(f"src.signals.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return found


@pytest.mark.parametrize(
    "path", sorted(p for p in PACKAGE.glob("*.py") if p.name != "__init__.py"), ids=lambda p: p.name
)
def test_a_package_module_imports_its_owner_never_the_facade(path: Path) -> None:
    assert "src.signals.afr" not in _imported_modules(path)
