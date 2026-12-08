"""The sensor-voltage-to-AFR transform (B06.7)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from src.signals.afr.baro import BARO_MISSING, BARO_STALE, BaroSamples
from src.signals.afr.calibration import AfrCalibration


@dataclass(frozen=True)
class VoltageAfr:
    """The voltage route's AFR per sample, and why a sample has none (B06.7)."""

    #: AFR with the ECM's barometric gain applied; ``NaN`` on a refused sample
    #: and on a voltage outside the transfer's domain.
    afr: pd.Series
    #: The gain applied (1.0 inside the ECM's skip window); ``NaN`` where refused.
    gain: pd.Series
    baro_missing: pd.Series
    baro_stale: pd.Series

    @property
    def refused(self) -> pd.Series:
        return self.baro_missing | self.baro_stale

    def refusals(self) -> dict[str, int]:
        """Rows per barometric refusal (zeros included)."""
        return {
            BARO_MISSING: int(self.baro_missing.sum()),
            BARO_STALE: int(self.baro_stale.sum()),
        }


def voltage_to_afr(
    voltage: pd.Series, calibration: AfrCalibration, *, baro: BaroSamples | None
) -> VoltageAfr:
    """A/F sensor voltage to AFR through the vehicle's declared chain (B06.7).

    Where the vehicle declares an ECM barometric gain (``calibration.baro_gain``,
    its transfer ``excludes: [baro_gain]``): ``x = voltage / volts_per_count``,
    the gain about stoich from ``baro`` as of each sample, then the transfer
    curve. ``baro`` is keyword-required: with a declared gain, ``None`` raises,
    and a sample whose baro is missing or older than ``baro_gain.max_age_s``
    gets no AFR and is counted under its refusal, never converted at gain 1.
    Without a declared gain the curve applies directly and ``baro`` must be
    ``None``. The curve clamps at its end points, as an ECM's table lookup does.

    What the ECM's own lambda still carries and this does not is
    ``calibration.voltage_residual_sources``.
    """
    transfer = calibration.voltage_transfer
    if transfer is None:
        raise ValueError("voltage_to_afr needs the calibration's voltage_transfer")
    gain_table = calibration.baro_gain
    volts = pd.to_numeric(voltage, errors="coerce").to_numpy(dtype=float)
    index = voltage.index
    valid = np.isfinite(volts) & (volts >= 0.0)
    if gain_table is None:
        if baro is not None:
            raise ValueError("this vehicle declares no barometric gain; pass baro=None")
        afr = np.where(valid, transfer.curve_afr(np.nan_to_num(volts)), np.nan)
        none = pd.Series(False, index=index, dtype=bool)
        return VoltageAfr(
            afr=pd.Series(afr, index=index, dtype=float),
            gain=pd.Series(np.where(valid, 1.0, np.nan), index=index, dtype=float),
            baro_missing=none,
            baro_stale=none.copy(),
        )
    if baro is None:
        raise ValueError(
            "this vehicle's ECM applies a barometric gain to the A/F voltage; "
            "voltage_to_afr needs baro (BaroSamples) for every sample"
        )
    if len(baro) != len(voltage):
        raise ValueError(f"baro has {len(baro)} samples for {len(voltage)} voltage samples")
    missing = ~np.isfinite(baro.kpa)
    with np.errstate(invalid="ignore"):
        fresh = baro.age_s <= gain_table.max_age_s
    stale = ~missing & ~fresh
    usable = ~missing & ~stale
    gain = np.full(len(volts), np.nan)
    gain[usable] = gain_table.gain(baro.kpa[usable])
    per_count = transfer.volts_per_count
    assert per_count is not None  # the provenance validator requires it with the gain
    stoich = float(gain_table.stoich_x2_counts)
    corrected = np.maximum(0.0, stoich + (volts / per_count - stoich) * gain) * per_count
    afr = np.where(usable & valid, transfer.curve_afr(np.nan_to_num(corrected)), np.nan)
    return VoltageAfr(
        afr=pd.Series(afr, index=index, dtype=float),
        gain=pd.Series(gain, index=index, dtype=float),
        baro_missing=pd.Series(missing, index=index, dtype=bool),
        baro_stale=pd.Series(stale, index=index, dtype=bool),
    )


def voltage_route_refusal(calibration: AfrCalibration | None) -> str | None:
    """Why no voltage-route AFR can be produced for this calibration, or ``None``."""
    if calibration is None or calibration.voltage_transfer is None:
        return "voltage-to-AFR transfer is unavailable"
    return None
