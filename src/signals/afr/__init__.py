"""Measured/target AFR reconstruction for tuning capture sessions.

One module per concern, each importing the module that owns what it needs,
never this package:

- :mod:`.calibration` the calibration schema (transfer curve, barometric gain,
  target maps) and its loader;
- :mod:`.baro` barometric pressure as of each voltage sample;
- :mod:`.transfer` the sensor-voltage-to-AFR transform;
- :mod:`.target` the load-axis refusal and the target-map lookup;
- :mod:`.flash_history` the flash history the lookup reads;
- :mod:`.frame` the appender that puts it all on a wide frame.

This package re-exports the public names so ``from src.signals.afr import X``
keeps working; ``tests/test_afr_package.py`` pins each re-export to its owner.
"""

from __future__ import annotations

from src.signals.afr.baro import BARO_MISSING, BARO_STALE, BaroSamples
from src.signals.afr.calibration import (
    BARO_GAIN_TERM,
    DEFAULT_TARGET_LOAD_AXIS,
    DEFAULT_TARGET_LOAD_AXIS_UNIT,
    LAMBDA_BANK_BALANCE_AF_VOLTAGE,
    LAMBDA_BANK_BALANCE_WIDEBAND,
    AfrCalibration,
    AfSensorBaroGain,
    AxisEdgeClamp,
    AxisOutOfRange,
    EcmTable1D,
    TargetAfrMap,
    TargetMapProvenance,
    VoltageAfrTransfer,
    VoltageResidualSource,
    VoltageTransferProvenance,
    WidebandPairVerification,
    load_afr_calibration,
)
from src.signals.afr.flash_history import FlashHistory, NoFlashHistory, RecordedClockFlashHistory
from src.signals.afr.frame import append_afr_channels
from src.signals.afr.target import (
    AFR_ERROR_CHANNELS,
    LOAD_AXIS_UNVERIFIED,
    TARGET_AFR,
    TARGET_AFR_CHANNELS,
    TARGET_MAP_UNRECORDED,
    TUNE_REVISION_UNKNOWN,
    ChannelUnits,
    LoadAxisUnavailableError,
    TargetAfrLookup,
    TargetRevisionRefusal,
    load_axis_refusal,
    target_afr,
    target_afr_by_revision,
    target_afr_refusal,
    target_load_axis,
    target_map_refusal,
)
from src.signals.afr.transfer import VoltageAfr, voltage_route_refusal, voltage_to_afr
from src.signals.fuel_cut import COMMANDED_EQUIV_RATIO_COLUMN, fuel_cut_rows

__all__ = [
    "AFR_ERROR_CHANNELS",
    "BARO_MISSING",
    "BARO_STALE",
    "COMMANDED_EQUIV_RATIO_COLUMN",
    "DEFAULT_TARGET_LOAD_AXIS",
    "DEFAULT_TARGET_LOAD_AXIS_UNIT",
    "LAMBDA_BANK_BALANCE_AF_VOLTAGE",
    "LAMBDA_BANK_BALANCE_WIDEBAND",
    "LOAD_AXIS_UNVERIFIED",
    "TARGET_AFR",
    "TARGET_AFR_CHANNELS",
    "TARGET_MAP_UNRECORDED",
    "TUNE_REVISION_UNKNOWN",
    "BARO_GAIN_TERM",
    "AfSensorBaroGain",
    "AfrCalibration",
    "AxisEdgeClamp",
    "AxisOutOfRange",
    "BaroSamples",
    "ChannelUnits",
    "EcmTable1D",
    "FlashHistory",
    "LoadAxisUnavailableError",
    "NoFlashHistory",
    "RecordedClockFlashHistory",
    "TargetAfrLookup",
    "TargetAfrMap",
    "TargetMapProvenance",
    "TargetRevisionRefusal",
    "VoltageAfr",
    "VoltageAfrTransfer",
    "VoltageResidualSource",
    "VoltageTransferProvenance",
    "WidebandPairVerification",
    "append_afr_channels",
    "fuel_cut_rows",
    "load_afr_calibration",
    "load_axis_refusal",
    "target_afr",
    "target_afr_by_revision",
    "target_afr_refusal",
    "target_load_axis",
    "target_map_refusal",
    "voltage_route_refusal",
    "voltage_to_afr",
]
