"""Append measured AFR, censor flags, target AFR and per-bank error to a frame."""

from __future__ import annotations

import logging

import pandas as pd

from src.config import VehicleParameters
from src.signals.afr.baro import BaroSamples
from src.signals.afr.calibration import (
    LAMBDA_BANK_BALANCE_AF_VOLTAGE,
    LAMBDA_BANK_BALANCE_WIDEBAND,
    AfrCalibration,
)
from src.signals.afr.flash_history import FlashHistory
from src.signals.afr.target import (
    AFR_ERROR_CHANNELS,
    TARGET_AFR,
    ChannelUnits,
    target_afr_by_revision,
    target_afr_refusal,
)
from src.signals.afr.transfer import VoltageAfr, voltage_to_afr
from src.signals.derived import _append_dependency_gap, _selected_input, fuel_properties
from src.signals.vehicle_signals import (
    af_sensor_voltage_columns,
    wideband_lambda_columns,
)

log = logging.getLogger(__name__)


#: Refusals already logged in this process: the live path featurizes every
#: tick, and one revision's refusal is news once.
_logged_refusals: set[str] = set()


def append_afr_channels(
    frame: pd.DataFrame,
    vehicle: VehicleParameters,
    calibration: AfrCalibration | None = None,
    *,
    channel_units: ChannelUnits | None,
    flash_history: FlashHistory,
) -> pd.DataFrame:
    """Append measured AFR, censor flags, target AFR and per-bank error.

    ``derived:TARGET_AFR`` and ``derived:AFR_ERROR_B*`` exist only where the
    map's load axis has a declared channel whose catalog unit (resolved by
    ``channel_units``) is the axis unit (:func:`target_afr_refusal` names why
    not, P02.13). They are absent otherwise, never computed from another
    load-like column. ``channel_units=None`` means no catalog, so no target.

    P02.16 — each row is looked up on the map of the revision ``flash_history``
    says was flashed at that row's timestamp (:func:`target_afr_by_revision`),
    on the live path and offline alike. It has no default: a calibration's
    ``active_revision`` applied to every session gave pre-flash sessions the
    wrong map. Rows whose revision has no map stay NaN, and the reason is
    logged once per process; the channels are absent when no row resolves one.

    B06.7 — where measured AFR falls back to the A/F sensor voltage, each row
    is converted at the ECM's barometric gain from the baro read as of that
    row (:meth:`BaroSamples.from_wide`). A row with no fresh baro has no AFR
    (logged once per process by refusal), never the gain-1 value.
    """
    out = frame.copy()
    # M01.3(a): every AFR here is compared with the calibration's (the voltage
    # route, the target maps), so a wideband's λ becomes AFR at the ECM's
    # scale, never the fuel's stoich (14.08 for E10 against the tables' 14.7).
    # With no calibration there is no ECM scale and nothing in that scale to
    # compare against, so the wideband-only AFR stays the fuel's mass ratio.
    scale = (
        calibration.afr_scale if calibration is not None else fuel_properties(vehicle).afr_stoich
    )
    transfer = calibration.voltage_transfer if calibration else None
    floor = transfer.censored_floor_afr if transfer else 10.0
    ceiling = transfer.censored_ceiling_afr if transfer else 18.0
    # B06.7: the voltage route converts each row at the ECM's barometric gain,
    # from the baro read as of that row; rows without one are refused.
    baro = (
        BaroSamples.from_wide(out, calibration.baro_gain.baro_channel)
        if calibration is not None and calibration.baro_gain is not None
        else None
    )
    for bank in (1, 2):
        measured: pd.Series | None = None
        # The bank's upstream wide-range lambda PID, which only the vehicle
        # can name for bank 2 (its O2 sensor layout decides the sensor number).
        for lambda_column in wideband_lambda_columns(bank):
            if measured is not None or lambda_column not in out:
                continue
            candidate = pd.to_numeric(out[lambda_column], errors="coerce") * scale
            # Presence is not the same as data. Bank-2 lambda is unsupported on
            # some ECUs (it stays in poll sets because that is a fact about one
            # vehicle), leaving an all-NaN column that must not shadow a
            # working voltage DID.
            measured = candidate if candidate.notna().any() else None
        # The vehicle's A/F sensor voltage channel (R05.4: named by the
        # vehicle in src.signals.vehicle_signals, never here).
        for voltage_column in af_sensor_voltage_columns(bank):
            if measured is not None or transfer is None or voltage_column not in out:
                continue
            assert calibration is not None
            converted = voltage_to_afr(out[voltage_column], calibration, baro=baro)
            _log_baro_refusals(f"derived:AFR_B{bank}", converted, calibration)
            measured = converted.afr if converted.afr.notna().any() else None
        if measured is not None:
            out[f"derived:AFR_B{bank}"] = measured
            out[f"derived:AFR_CENSORED_B{bank}"] = measured.le(floor) | measured.ge(ceiling)

    _append_lambda_bank_balances(out, calibration, baro, floor=floor, ceiling=ceiling)

    if calibration is None or not calibration.target_maps or "obd:RPM" not in out:
        return out
    # Every recorded map shares one load axis today; a refused axis refuses
    # them all, before any revision is resolved.
    if any(
        target_afr_refusal(target, channel_units=channel_units) is not None
        for target in calibration.target_maps
    ):
        return out
    try:
        lookup = target_afr_by_revision(
            out, calibration, flash_history, channel_units=channel_units
        )
    except KeyError:
        # The verified axis channel was not captured on this frame.
        return out
    for refusal in lookup.refusals:
        if refusal.reason not in _logged_refusals:
            _logged_refusals.add(refusal.reason)
            log.warning("derived:TARGET_AFR withheld on %d rows: %s", refusal.rows, refusal.reason)
    if not lookup.revisions_used:
        return out
    out[TARGET_AFR] = lookup.values
    for bank, error_column in zip((1, 2), AFR_ERROR_CHANNELS, strict=True):
        measured_column = f"derived:AFR_B{bank}"
        if measured_column in out:
            out[error_column] = (out[measured_column] - out[TARGET_AFR]).where(
                ~out[f"derived:AFR_CENSORED_B{bank}"]
            )
    return out


def _log_baro_refusals(output: str, converted: VoltageAfr, calibration: AfrCalibration) -> None:
    """Log once per process that a voltage-route channel lost rows to baro (B06.7)."""
    if calibration.baro_gain is None:
        return
    for state, rows in converted.refusals().items():
        if not rows:
            continue
        reason = (
            f"{state}: {output} needs {calibration.baro_gain.baro_channel} as of each row "
            f"(within {calibration.baro_gain.max_age_s:g} s) for the ECM's barometric gain"
        )
        if reason not in _logged_refusals:
            _logged_refusals.add(reason)
            log.warning("%s withheld on %d rows: %s", output, rows, reason)


def _append_lambda_bank_balances(
    out: pd.DataFrame,
    calibration: AfrCalibration | None,
    baro: BaroSamples | None,
    *,
    floor: float,
    ceiling: float,
) -> None:
    """Append the per-instrument-pair λ bank balances (B05.8), in place.

    Each bank's reading becomes λ on its own before the difference, and a
    censored reading (at the transfer's floor or the fuel-cut ceiling) is no
    measurement, so the balance is missing there rather than a rail-to-value
    difference. Every input's freshness feeds the output's ``__gap``: for the
    A/F voltage pair that includes the barometric pressure both banks are
    corrected with (B06.7); without a baro column there is no balance.
    """
    pairs: list[tuple[str, tuple[tuple[str, ...], ...]]] = []
    if calibration is not None and calibration.voltage_transfer is not None:
        baro_group = (
            ((calibration.baro_gain.baro_channel,),) if calibration.baro_gain is not None else ()
        )
        pairs.append(
            (
                LAMBDA_BANK_BALANCE_AF_VOLTAGE,
                (af_sensor_voltage_columns(1), af_sensor_voltage_columns(2), *baro_group),
            )
        )
    if calibration is not None and calibration.wideband_bank_balance is not None:
        pairs.append(
            (LAMBDA_BANK_BALANCE_WIDEBAND, (wideband_lambda_columns(1), wideband_lambda_columns(2)))
        )
    if not pairs:
        return
    assert calibration is not None
    # M01.3(a): the voltage route's AFR is in the ECM's scale, so it divides
    # back to λ by that scale; the configured fuel's stoich is not it.
    scale = calibration.afr_scale
    for output, groups in pairs:
        selected = [_selected_input(out, group) for group in groups]
        if any(column is None for column in selected):
            continue
        columns = [str(column) for column in selected[:2]]
        lambdas = []
        for column in columns:
            if output == LAMBDA_BANK_BALANCE_AF_VOLTAGE:
                assert calibration is not None
                converted = voltage_to_afr(out[column], calibration, baro=baro)
                _log_baro_refusals(output, converted, calibration)
                afr = converted.afr
            else:
                afr = pd.to_numeric(out[column], errors="coerce") * scale
            lambdas.append((afr / scale).where((afr > floor) & (afr < ceiling)))
        out[output] = (lambdas[0] - lambdas[1]).astype(float)
        _append_dependency_gap(out, output, *groups)
