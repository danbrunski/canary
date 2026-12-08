"""The AFR calibration schema: transfer curve, barometric gain, target maps (B06, P02)."""

from __future__ import annotations

from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import Field, model_validator

from src.signals.vehicle_signals import (
    af_sensor_baro_columns,
)
from src.strict_model import StrictModel
from src.yaml_load import load_yaml


class VoltageAfrPoint(StrictModel):
    voltage: float
    afr: float = Field(gt=0)


#: B06.7 — the name of the barometric-gain term in a transfer's ``excludes``.
#: A transfer that names it gets :func:`voltage_to_afr`'s per-sample gain from
#: ``AfrCalibration.baro_gain``; every other excluded term is a declared
#: residual source (``AfrCalibration.voltage_residual_sources``) of that name.
BARO_GAIN_TERM = "baro_gain"

#: A hex address as firmware notes write it (``0xE644``, ``0xFFFF4CA4``).
_HEX_ADDRESS = r"^0x[0-9A-Fa-f]+$"


class EcmTable1D(StrictModel):
    """A 1-D ECM lookup as read from the image: raw breakpoints and values."""

    address: str = Field(pattern=_HEX_ADDRESS)
    axis_address: str = Field(pattern=_HEX_ADDRESS)
    #: Breakpoints in the ECM's input counts.
    axis_counts: list[int] = Field(min_length=2)
    #: Values in AFR x ``afr_scale_inverse`` (500 on the Xterra: lambda x 7350).
    values: list[int] = Field(min_length=2)
    afr_scale_inverse: int = Field(gt=0)

    @model_validator(mode="after")
    def _shape(self) -> EcmTable1D:
        if len(self.axis_counts) != len(self.values):
            raise ValueError("ECM table axis and values must be the same length")
        axis = self.axis_counts
        if any(left >= right for left, right in zip(axis, axis[1:], strict=False)):
            raise ValueError("ECM table axis must be strictly increasing")
        return self


class VoltageTransferProvenance(StrictModel):
    """Where a vehicle's voltage transfer came from, and what it leaves out.

    Optional and per vehicle. A ``rom_table`` transfer *is* an ECM table: its
    points must equal ``table`` at ``volts_per_count`` exactly, so the curve
    and its stated source cannot drift apart. ``excludes`` names the terms of
    the ECM's own chain the curve leaves out (B06.7): :data:`BARO_GAIN_TERM`
    needs ``AfrCalibration.baro_gain``; any other name needs a residual source.
    """

    method: Literal["rom_table", "log_cross_reference", "datasheet"]
    #: The image, log or document it was taken from.
    source: str = Field(min_length=1)
    table: EcmTable1D | None = None
    #: The curve's voltage per ECM input count (Xterra: 0.0025 V; the DID
    #: decodes at 0.005 V and the table input is twice the DID word).
    volts_per_count: float | None = Field(default=None, gt=0)
    excludes: list[str] = Field(default_factory=list)
    image_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    verified_on: date
    notes: str = ""

    @model_validator(mode="after")
    def _consistent(self) -> VoltageTransferProvenance:
        if len(set(self.excludes)) != len(self.excludes):
            raise ValueError("voltage transfer excludes lists a term twice")
        if self.method == "rom_table" and (self.table is None or self.volts_per_count is None):
            raise ValueError("a rom_table transfer needs its table and volts_per_count")
        if BARO_GAIN_TERM in self.excludes and self.volts_per_count is None:
            raise ValueError(
                "a transfer that excludes the barometric gain needs volts_per_count: the "
                "gain is applied in the ECM's input counts"
            )
        return self


class VoltageAfrTransfer(StrictModel):
    points: list[VoltageAfrPoint] = Field(min_length=2)
    censored_floor_afr: float = Field(default=10.0, gt=0)
    #: Decel fuel cut stops injection entirely, so the sensor reports nearly
    #: pure air. Those samples are not a lean *mixture* and must not reach the
    #: error surface — a cell holding sustained overrun would otherwise read as
    #: a large lean error and invite exactly the wrong correction.
    censored_ceiling_afr: float = Field(default=18.0, gt=0)
    #: B06.7 — optional; required by a vehicle whose ECM applies terms the
    #: curve leaves out (it names them in ``excludes``).
    provenance: VoltageTransferProvenance | None = None

    @model_validator(mode="after")
    def _floor_below_ceiling(self) -> VoltageAfrTransfer:
        if self.censored_floor_afr >= self.censored_ceiling_afr:
            raise ValueError("censored_floor_afr must be below censored_ceiling_afr")
        return self

    @model_validator(mode="after")
    def _ordered(self) -> VoltageAfrTransfer:
        volts = [point.voltage for point in self.points]
        if any(left >= right for left, right in zip(volts, volts[1:], strict=False)):
            raise ValueError("voltage transfer points must be strictly increasing")
        return self

    @model_validator(mode="after")
    def _is_its_table(self) -> VoltageAfrTransfer:
        """A ``rom_table`` transfer's points are the table, exactly."""
        provenance = self.provenance
        if provenance is None or provenance.method != "rom_table":
            return self
        table, per_count = provenance.table, provenance.volts_per_count
        assert table is not None and per_count is not None
        expected = [
            (count * per_count, value / table.afr_scale_inverse)
            for count, value in zip(table.axis_counts, table.values, strict=True)
        ]
        actual = [(point.voltage, point.afr) for point in self.points]
        if len(actual) != len(expected) or any(
            abs(av - ev) > 1e-9 or abs(aa - ea) > 1e-9
            for (av, aa), (ev, ea) in zip(actual, expected, strict=True)
        ):
            raise ValueError(
                f"a rom_table transfer must equal ECM table {table.address} at "
                f"{per_count} V per count exactly; its points differ"
            )
        return self

    def curve_afr(self, voltage: np.ndarray) -> np.ndarray:
        """The curve at ``voltage``, clamped to its end points (an ECM's table
        lookup clamps both ends)."""
        volts = np.asarray([point.voltage for point in self.points], dtype=float)
        afr = np.asarray([point.afr for point in self.points], dtype=float)
        return np.asarray(np.interp(np.asarray(voltage, dtype=float), volts, afr), dtype=float)

    @property
    def excludes(self) -> list[str]:
        return [] if self.provenance is None else list(self.provenance.excludes)

    @property
    def volts_per_count(self) -> float | None:
        return None if self.provenance is None else self.provenance.volts_per_count


class BaroWordScale(StrictModel):
    """``kPa = word * scale + offset`` for the ECM's raw baro word ``0xFFFF4C30``.

    The arithmetic Mode 01 PID 0x33 reports (``(word * 58 / 128 + 27724) /
    512``), so a table axis in raw counts and the PID read one scale.
    """

    scale: float = Field(gt=0)
    offset: float
    basis: str = Field(min_length=1)

    def kpa(self, word: float) -> float:
        return word * self.scale + self.offset


class BaroGainSkip(StrictModel):
    """The raw baro window inside which the ECM leaves the word uncorrected."""

    word_min: int = Field(ge=0, le=0xFFFF)
    word_max: int = Field(ge=0, le=0xFFFF)
    basis: str = Field(min_length=1)

    @model_validator(mode="after")
    def _ordered(self) -> BaroGainSkip:
        if self.word_min > self.word_max:
            raise ValueError("skip word_min must not exceed word_max")
        return self


class BaroGainProvenance(StrictModel):
    method: Literal["rom_decompile", "datasheet", "measured"]
    revision: str = Field(min_length=1)
    image_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    #: Routines and words the arithmetic was read from.
    code: list[str] = Field(min_length=1)
    verified_on: date
    #: The check on logged data: the gain a fit selects against PID 0x24,
    #: beside the gain this table predicts from the session's baro.
    checked_on_data: str = Field(min_length=1)


class AfSensorBaroGain(StrictModel):
    """The ECM's barometric gain on the A/F sensor word (B06.7).

    Before its AFR table the ECM rescales the doubled voltage word about
    stoich: ``x2' = stoich + (x2 - stoich) * k_unity / k``, with ``k`` looked
    up on its raw barometric pressure. PID 0x24/0x28 carry the result; a
    transfer recorded without it reads lean of them on the rich side at
    altitude (+1.5 % at lambda 0.85-0.90 at ~81 kPa, +3.9 % at 0.70-0.80).
    :func:`voltage_to_afr` applies it per sample, from the barometric
    pressure as of that sample, and refuses a sample with none rather than
    assume sea level.
    """

    #: The channel reporting the ECM's own barometric pressure.
    baro_channel: str = Field(min_length=1)
    #: A sample takes the newest baro read at or before it, no older than
    #: this; older is ``baro_stale``, none is ``baro_missing``.
    max_age_s: float = Field(gt=0)
    max_age_basis: str = Field(min_length=1)
    #: The channel's resolution and how the ECM rounds to it (PID 0x33 is
    #: floored, so a read is the bottom of a 1 kPa interval and the gain is
    #: looked up at its middle).
    pid_resolution_kpa: float = Field(gt=0)
    pid_rounding: Literal["floor", "nearest"]
    stoich_x2_counts: int = Field(gt=0)
    stoich_address: str = Field(pattern=_HEX_ADDRESS)
    #: ``k`` at which the gain is 1.
    k_unity: int = Field(gt=0)
    #: ``k`` is a byte in the ECM: whole counts, rounding not decoded.
    k_resolution: int = Field(ge=0)
    table_address: str = Field(pattern=_HEX_ADDRESS)
    axis_address: str = Field(pattern=_HEX_ADDRESS)
    #: The lookup's axis: the raw baro word's high byte (``word >> 8``) ...
    axis_raw: list[int] = Field(min_length=2)
    #: ... and the same breakpoints in kPa (checked against ``word_scale``).
    axis_kpa: list[float] = Field(min_length=2)
    k: list[int] = Field(min_length=2)
    word_scale: BaroWordScale
    skip: BaroGainSkip
    provenance: BaroGainProvenance

    @model_validator(mode="after")
    def _table(self) -> AfSensorBaroGain:
        if not len(self.axis_raw) == len(self.axis_kpa) == len(self.k):
            raise ValueError("baro gain axis_raw, axis_kpa and k must be the same length")
        if any(left > right for left, right in zip(self.axis_raw, self.axis_raw[1:], strict=False)):
            raise ValueError("baro gain axis_raw must be non-decreasing")
        if any(value <= 0 for value in self.k):
            raise ValueError("baro gain k must be positive (the ECM divides by it)")
        for raw, kpa in zip(self.axis_raw, self.axis_kpa, strict=True):
            expected = self.word_scale.kpa(raw * 256)
            if abs(expected - kpa) > 0.01:
                raise ValueError(
                    f"baro gain axis_kpa {kpa} disagrees with raw {raw} through word_scale "
                    f"({expected:.2f} kPa)"
                )
        if len(self._strict_axis()[0]) < 2:
            raise ValueError("baro gain axis needs two distinct breakpoints")
        if self.baro_channel not in af_sensor_baro_columns():
            raise ValueError(
                f"baro gain channel {self.baro_channel!r} is not declared as any vehicle's "
                "A/F sensor baro input (src.signals.vehicle_signals AF_SENSOR_BARO), so the "
                "derived-channel registry would not name it as an input of the voltage route"
            )
        return self

    def _strict_axis(self) -> tuple[np.ndarray, np.ndarray]:
        """The axis without the ROM's repeated end padding (``255, 255, ...``)."""
        keep = [0]
        for index in range(1, len(self.axis_raw)):
            if self.axis_raw[index] > self.axis_raw[keep[-1]]:
                keep.append(index)
        return (
            np.asarray([self.axis_kpa[i] for i in keep], dtype=float),
            np.asarray([self.k[i] for i in keep], dtype=float),
        )

    @property
    def skip_kpa(self) -> tuple[float, float]:
        return (self.word_scale.kpa(self.skip.word_min), self.word_scale.kpa(self.skip.word_max))

    def estimated_kpa(self, reported_kpa: np.ndarray) -> np.ndarray:
        """The ECM's baro from the channel's reading: the middle of the
        interval a floor-rounded reading stands for."""
        reported = np.asarray(reported_kpa, dtype=float)
        if self.pid_rounding == "floor":
            return reported + self.pid_resolution_kpa / 2.0
        return reported

    def k_at(self, reported_kpa: np.ndarray) -> np.ndarray:
        """The table's ``k`` at each reading (continuous; clamped at the axis ends)."""
        axis, k = self._strict_axis()
        return np.asarray(np.interp(self.estimated_kpa(reported_kpa), axis, k), dtype=float)

    def gain(self, reported_kpa: np.ndarray) -> np.ndarray:
        """``k_unity / k`` per reading, 1 inside the ECM's skip window."""
        kpa = self.estimated_kpa(reported_kpa)
        low, high = self.skip_kpa
        return np.where((kpa >= low) & (kpa <= high), 1.0, self.k_unity / self.k_at(reported_kpa))


class VoltageResidualSource(StrictModel):
    """A term PID 0x24/0x28 carry and the voltage route does not (B06.7).

    Neither is modelled: one needs a memory read, the other the ECM's rpm and
    base fuel schedule at the same instant. Each is declared with its bounds
    per bank, in AFR, as *PID minus route*, so a residual between the two can
    say what it may contain and a tolerance can be built from the bounds.
    """

    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    #: Where the term lives, per bank (RAM word or calibration table).
    addresses: dict[int, str]
    #: ``[low, high]`` AFR per bank.
    bounds_afr: dict[int, tuple[float, float]]
    #: How the term could be read: a memory read, from the operating point it
    #: is looked up on, or not at all.
    observable: Literal["memory_read", "operating_point", "not_observable"]
    basis: str = Field(min_length=1)
    #: For a table-driven term: the table per bank (rows x columns) in AFR x
    #: ``table_afr_scale_inverse``. Its bounds must be the table's range.
    table_afr_x500: dict[int, list[list[int]]] | None = None
    table_afr_scale_inverse: int = Field(default=500, gt=0)

    @model_validator(mode="after")
    def _bounds(self) -> VoltageResidualSource:
        if set(self.addresses) != set(self.bounds_afr):
            raise ValueError(f"{self.name}: addresses and bounds_afr must name the same banks")
        for bank, (low, high) in self.bounds_afr.items():
            if low > high:
                raise ValueError(f"{self.name}: bank {bank} bound low exceeds high")
        if self.table_afr_x500 is not None:
            for bank, rows in self.table_afr_x500.items():
                values = [value for row in rows for value in row]
                scale = float(self.table_afr_scale_inverse)
                expected = (min(values) / scale, max(values) / scale)
                declared = self.bounds_afr.get(bank)
                if declared is None or any(
                    abs(a - b) > 1e-9 for a, b in zip(declared, expected, strict=True)
                ):
                    raise ValueError(
                        f"{self.name}: bank {bank} bounds {declared} are not its table's "
                        f"range {expected}"
                    )
        return self


class TargetMapProvenance(StrictModel):
    method: Literal["uprev_rom_editor_transcription", "verified_rom_decode"]
    rom_file: str
    rom_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    rom_modified_at: datetime
    recorded_on: date
    map_slot: int = Field(default=1, ge=1)
    cell_decode: str
    guide_reference: str
    notes: str = ""


#: The load axis every target map declares today, and its unit. The lookup
#: resolves its load input from the vehicle's verified channel for this axis
#: (``src.signals.vehicle_signals.LOAD_AXIS_CHANNELS``), never from a column
#: name in shared code.
TargetLoadAxis = Literal["base_fuel_schedule"]
TargetLoadAxisUnit = Literal["ms"]
DEFAULT_TARGET_LOAD_AXIS: TargetLoadAxis = "base_fuel_schedule"
DEFAULT_TARGET_LOAD_AXIS_UNIT: TargetLoadAxisUnit = "ms"


class AxisEdgeClamp(StrictModel):
    """Evidence that the ECM reads a point beyond one edge of the map's axis as
    that edge's row or column (P02.15).

    A declaration cannot exist without its evidence: every field but ``notes``
    is required. The check that earns one is the ECM's own target, logged
    beside the load and rpm (UpRev's TARGET AFR), matched against the edge on
    rows past it, and the same rows *failing* the obvious alternatives (linear
    extrapolation from the two edge rows or columns, the next one in), so that
    a constant matching a constant is not the evidence.
    """

    behaviour: Literal["clamp"]
    method: Literal["uprev_target_afr_log_match"]
    #: The logs (session directories) the rows came from.
    logs: list[str] = Field(min_length=1)
    #: The revision whose map the logged target was matched against.
    revision: str = Field(min_length=1)
    #: The rpm band of the rows counted.
    rpm_min: float
    rpm_max: float
    rows: int = Field(ge=1)
    rows_within_tolerance: int = Field(ge=0)
    tolerance_afr: float = Field(gt=0)
    max_error_afr: float = Field(ge=0)
    median_error_afr: float = Field(ge=0)
    #: How the alternatives scored on the same rows.
    alternatives: str = Field(min_length=1)
    verified_on: date
    notes: str = ""

    @model_validator(mode="after")
    def _counts(self) -> AxisEdgeClamp:
        if self.rows_within_tolerance > self.rows:
            raise ValueError("rows_within_tolerance cannot exceed rows")
        if self.rpm_min > self.rpm_max:
            raise ValueError("rpm_min must not exceed rpm_max")
        if self.median_error_afr > self.max_error_afr:
            raise ValueError("median_error_afr cannot exceed max_error_afr")
        return self


class AxisOutOfRange(StrictModel):
    """What the ECM does with a point beyond each edge of one of the map's axes.

    An edge with no evidence record is ``None``, and rows past it get no
    target (NaN), which is also what a map without the block does.
    """

    below_first: AxisEdgeClamp | None = None
    above_last: AxisEdgeClamp | None = None


class TargetAfrMap(StrictModel):
    revision: str
    load_axis_name: TargetLoadAxis = DEFAULT_TARGET_LOAD_AXIS
    load_axis_unit: TargetLoadAxisUnit = DEFAULT_TARGET_LOAD_AXIS_UNIT
    rpm_breakpoints: list[float] = Field(min_length=2)
    load_breakpoints: list[float] = Field(min_length=2)
    afr: list[list[float]]
    raw_rpm_breakpoints: list[int] | None = None
    raw_load_breakpoints: list[int] | None = None
    raw_values: list[list[int]] | None = None
    provenance: TargetMapProvenance | None = None
    #: P02.15. ``None``: a point off that axis has no target, at either edge.
    load_axis_out_of_range: AxisOutOfRange | None = None
    rpm_axis_out_of_range: AxisOutOfRange | None = None

    @property
    def clamps_below_first_load(self) -> bool:
        edges = self.load_axis_out_of_range
        return edges is not None and edges.below_first is not None

    @property
    def clamps_above_last_load(self) -> bool:
        edges = self.load_axis_out_of_range
        return edges is not None and edges.above_last is not None

    @property
    def clamps_below_first_rpm(self) -> bool:
        edges = self.rpm_axis_out_of_range
        return edges is not None and edges.below_first is not None

    @property
    def clamps_above_last_rpm(self) -> bool:
        edges = self.rpm_axis_out_of_range
        return edges is not None and edges.above_last is not None

    @model_validator(mode="after")
    def _rectangular(self) -> TargetAfrMap:
        if len(self.afr) != len(self.rpm_breakpoints) or any(
            len(row) != len(self.load_breakpoints) for row in self.afr
        ):
            raise ValueError("target AFR grid must be rpm_breakpoints x load_breakpoints")
        for values, name in (
            (self.rpm_breakpoints, "rpm"),
            (self.load_breakpoints, "load"),
        ):
            if any(left >= right for left, right in zip(values, values[1:], strict=False)):
                raise ValueError(f"{name} breakpoints must be strictly increasing")
        if self.raw_rpm_breakpoints is not None and len(self.raw_rpm_breakpoints) != len(
            self.rpm_breakpoints
        ):
            raise ValueError("raw rpm breakpoints must match decoded rpm breakpoints")
        if self.raw_load_breakpoints is not None and len(self.raw_load_breakpoints) != len(
            self.load_breakpoints
        ):
            raise ValueError("raw load breakpoints must match decoded load breakpoints")
        if self.raw_values is not None and (
            len(self.raw_values) != len(self.rpm_breakpoints)
            or any(len(row) != len(self.load_breakpoints) for row in self.raw_values)
        ):
            raise ValueError("raw target grid must be rpm_breakpoints x load_breakpoints")
        return self


#: How this ECM reports Mode-01 PID 0x44 (`COMMANDED_EQUIV_RATIO`).
#:
#: J1979 calls the field "equivalence ratio" without settling which one, and
#: φ (fuel/air) and λ (air/fuel) are reciprocals that **both read 1.0 at
#: stoich** — so the convention is invisible in closed loop and only reveals
#: itself under enrichment. Measured on the Xterra 2026-08-05: at WOT the
#: value reads 1.109-1.242, which as λ would be a commanded 16.3-18.3 AFR (no
#: ECU commands that under power, and it produced a -27 % phantom delivery
#: error). As φ it gives 11.83-13.25, matching the ROM fuel-target curve to
#: -0.4 %. See commit 78592f4 and `decode_commanded_lambda`.
#:
#: ``unverified`` is the honest default for a vehicle nobody has checked at
#: WOT: the derived commanded-AFR channel refuses rather than guessing.
EquivRatioConvention = Literal["phi", "lambda", "unverified"]


#: B05.8 — bank 1 minus bank 2 measured λ from the vehicle's A/F sensor
#: voltages, both through the profile's one verified voltage transfer (held-out
#: MAE 0.029 AFR per bank, the two banks agreeing: ``afr_calibration.yaml``).
#: A voltage difference is not a mixture difference -- the transfer is
#: non-linear (about 2 AFR/V rich of stoich, 3.9 AFR/V lean) -- so the
#: balance is taken in λ, after each bank's own conversion.
#: B06.7 renamed it (was ``derived:LAMBDA_BANK_BALANCE_AF_VOLTAGE``) when each
#: bank's conversion gained the ECM's barometric gain: away from stoich the
#: balance scales by ~1.13 at 80 kPa and a row without fresh baro has none, so
#: a model fitted on the gain-1 values must not be served these. The new name
#: changes the ``afr_bank_balance_robust`` recipe's contract fingerprint, which
#: flags the deployed fit ``contract_changed:recipe`` until it is refitted.
LAMBDA_BANK_BALANCE_AF_VOLTAGE = "derived:LAMBDA_BANK_BALANCE_AF_VOLTAGE_BARO"
#: The same balance from the vehicle's two wide-range lambda PIDs. Produced
#: only once ``AfrCalibration.wideband_bank_balance`` records that the bank-2
#: PID agrees with the A/F voltage path (D03.34): an unverified PID pairing
#: never becomes a channel a model could fit on. A second name, not a new
#: source behind the old one, so a model fitted on one instrument pair is
#: never served the other.
LAMBDA_BANK_BALANCE_WIDEBAND = "derived:LAMBDA_BANK_BALANCE_WIDEBAND"


class WidebandPairVerification(StrictModel):
    """Known-answer evidence that the wide-range lambda PIDs may be paired (D03.34).

    The bank-2 PID (0x28 on the Xterra) is new and its scale is only known
    to be λ by the J1979 definition. Before its balance against bank 1's PID
    is a channel, a session holding both it and the A/F voltage DID must show
    they agree the way bank 1's PID and DID do: ``compare_channels`` on
    same-instant pairs through the voltage transfer, with the per-sample
    ratio read, not only the fit.
    """

    session: str = Field(min_length=1)
    #: e.g. ``compare_channels obd:O2_WR_LAMBDA_S5 -> <vehicle bank-2 A/F voltage DID>``.
    comparison: str = Field(min_length=1)
    n_pairs: int = Field(ge=30)
    ratio_median: float = Field(gt=0)
    #: Spread of the per-sample ratio (fraction, e.g. 0.005 for 0.5 %).
    ratio_spread: float = Field(ge=0)
    verified_on: date
    basis: str = Field(min_length=1)


class AfrCalibration(StrictModel):
    schema_version: int = 1
    provenance: dict[str, str] = Field(default_factory=dict)
    active_revision: str | None = None
    #: M01.3(a) — the AFR this ECM states at λ = 1, required: the constant its
    #: author chose for every AFR it holds or produces (the A/F voltage table,
    #: the target maps, the residual-source bounds), and so the scale of every
    #: AFR derived here from λ or φ. A property of the ECM's program, not of
    #: the fuel: the Xterra's tables are λ × 7350 = AFR × 500, i.e. λ × 14.7,
    #: whatever is in the tank. Converting these AFRs with the configured
    #: fuel's stoich read every voltage-route λ 4.3 % lean the day the profile
    #: said E10. Fuel-mass arithmetic uses the fuel's stoich
    #: (:func:`src.signals.derived.fuel_properties`); nothing here does.
    afr_scale: float = Field(gt=0)
    #: Per-vehicle, because it is an ECM behaviour rather than a standard.
    commanded_equiv_ratio_convention: EquivRatioConvention = "unverified"
    voltage_transfer: VoltageAfrTransfer | None = None
    #: B06.7 — the ECM's barometric gain on the A/F voltage word, declared by
    #: a vehicle whose ECM applies one (its transfer ``excludes: [baro_gain]``):
    #: :func:`voltage_to_afr` then applies it and refuses a sample without baro.
    baro_gain: AfSensorBaroGain | None = None
    #: B06.7 — every other term of the ECM's chain the transfer excludes, with
    #: its bounds: what a voltage-route residual against PID 0x24 may contain.
    voltage_residual_sources: list[VoltageResidualSource] = Field(default_factory=list)
    target_maps: list[TargetAfrMap] = Field(default_factory=list)
    #: B05.8 — ``None`` until the bank-2 wide-range PID is verified; until
    #: then ``LAMBDA_BANK_BALANCE_WIDEBAND`` is never produced.
    wideband_bank_balance: WidebandPairVerification | None = None

    @model_validator(mode="after")
    def _voltage_chain_accounted(self) -> AfrCalibration:
        """Every term the transfer leaves out is applied or declared (B06.7)."""
        transfer = self.voltage_transfer
        declared = [source.name for source in self.voltage_residual_sources]
        if len(set(declared)) != len(declared):
            raise ValueError("voltage_residual_sources names a term twice")
        if transfer is None:
            if self.baro_gain is not None or declared:
                raise ValueError(
                    "baro_gain and voltage_residual_sources describe a voltage transfer, "
                    "and this calibration has none"
                )
            return self
        excluded = set(transfer.excludes)
        if BARO_GAIN_TERM in excluded and self.baro_gain is None:
            raise ValueError(
                "the voltage transfer excludes the ECM's barometric gain, so baro_gain is "
                "required: without it every voltage-route AFR is the gain-1 reading (on the "
                "Xterra lean of PID 0x24 by ~1.5-3.9 % rich of stoich at 81 kPa; B06.7)"
            )
        if BARO_GAIN_TERM not in excluded and self.baro_gain is not None:
            raise ValueError(
                "baro_gain is declared, but the voltage transfer does not name baro_gain in "
                "its provenance excludes: say what the curve leaves out"
            )
        missing = sorted(excluded - {BARO_GAIN_TERM} - set(declared))
        extra = sorted(set(declared) - excluded)
        if missing or extra:
            raise ValueError(
                "voltage_residual_sources must declare exactly the terms the transfer "
                f"excludes besides baro_gain: missing {missing}, not excluded {extra}"
            )
        return self

    def residual_source(self, name: str) -> VoltageResidualSource:
        for source in self.voltage_residual_sources:
            if source.name == name:
                return source
        raise KeyError(f"no voltage residual source named {name!r}")

    def commanded_afr(self, value: float) -> float:
        """Convert a raw PID 0x44 reading to commanded AFR, in :attr:`afr_scale`.

        Raises when the convention is unverified — a wrong guess here is a
        reciprocal, i.e. an error that grows with how rich the target is,
        and it is silent at idle where most sanity-checking happens.
        """
        if self.commanded_equiv_ratio_convention == "unverified":
            raise ValueError(
                "commanded_equiv_ratio_convention is 'unverified' for this vehicle: "
                "phi and lambda are reciprocals and agree at stoich, so the convention "
                "must be checked under enrichment (WOT). Log PID 0x44 at wide-open "
                "throttle and compare 14.7/value against 14.7*value with the ROM "
                "target curve, then record the winner in afr_calibration.yaml."
            )
        if value <= 0:
            raise ValueError(f"equivalence ratio must be positive, got {value}")
        if self.commanded_equiv_ratio_convention == "phi":
            return self.afr_scale / value
        return self.afr_scale * value

    def commanded_afr_series(self, ratio: pd.Series) -> pd.Series:
        """Convert a series of raw PID 0x44 readings, fuel cut included.

        A reading of exactly zero is decel fuel cut — the ECU is commanding no
        target at all — so it becomes ``NaN`` (no commanded AFR), never an
        error. Only :meth:`commanded_afr` on a single value refuses a
        non-positive ratio; applied row by row it raised "equivalence ratio
        must be positive, got 0.0" and cost four sessions of the 2026-09-21
        corpus run. Callers that need to *count* the cut samples test
        ``ratio <= 0`` themselves (``delivery_error`` reports them as the
        ``fuel_cut`` gate).

        Still refuses an unverified convention, once per call, probing with a
        positive value so a session that opens on fuel cut is not mistaken
        for a malformed one.
        """
        numeric = pd.to_numeric(ratio, errors="coerce")
        positive = numeric[numeric > 0].dropna()
        probe = float(positive.iloc[0]) if not positive.empty else 1.0
        self.commanded_afr(probe)
        valid = numeric.where(numeric > 0)
        if self.commanded_equiv_ratio_convention == "phi":
            return self.afr_scale / valid
        return self.afr_scale * valid

    def target_map(self, revision: str) -> TargetAfrMap | None:
        """The map recorded for exactly ``revision``, or ``None``.

        No fallback (P02.16): ``active_revision`` used to stand in for a missing
        or unknown revision, which labelled the active map as any session's.
        A caller with no revision has no map, and must say so.
        """
        return next((item for item in self.target_maps if item.revision == revision), None)


def load_afr_calibration(path: Path) -> AfrCalibration:
    return _load_afr_calibration_cached(path, path.stat().st_mtime_ns)


@lru_cache(maxsize=16)
def _load_afr_calibration_cached(path: Path, mtime_ns: int) -> AfrCalibration:
    del mtime_ns
    return AfrCalibration.model_validate(load_yaml(path.read_text()))
