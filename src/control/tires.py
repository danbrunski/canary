"""Tire wear from GPS: the trip digests' rolling circumference, trended.

Every drive's ``rolling_circumference.json`` holds the driven tires' rolling
circumference over its steady cruise (:mod:`src.analysis.rolling_circumference`;
written by the trip-end digest, by trip end alone when the digest is refused,
and by ``scripts/backfill_rolling_circumference.py``). One
millimetre of tread is 2π mm of circumference, so a change in circumference
is a change in tread depth:

    Δdepth = ΔC / 2π

That is a **trend**, not an absolute depth. A tire model predicts the
circumference to ~±1 % (±4 mm of tread), far worse than the wear it would
track. So absolute depth needs one gauge reading, recorded on the vehicle
ledger as a ``tires: {action: tread_measured, tread_depth_mm}`` event: the
drives around it fix the circumference that depth corresponds to, and later
drives move it.

What this reads, and nothing else: those sidecars (small JSON) and the
ledger. Safe to serve live on the Pi.

Rules:
- A ``rotated`` or ``replaced`` event starts a new series. The driven axle
  then carries different tires, so drives either side never trend together,
  and an earlier gauge reading stops applying.
- A ``pressure_changed`` event since the baseline is named in ``caveats``.
  About 6 psi moves the circumference as much as ~0.8 mm of tread.
- Drives measured by a different method version are never combined. Ones left
  by an older version are counted in ``caveats`` with the script that measures
  them again (2 since 2026-12-31, M01.11: the GPS delay is taken off).
- Uncertainty comes from the drives themselves (their scatter / √n).
- Every aggregate over drives (the baseline, the current figure, the drives
  since the gauge reading) weighs a drive by 1/(SE² + τ²), never equally (D03.35
  b). The SE is the one the drive's sidecar carries, the standard error of its
  median (``se_pct``, 1.2533 σ/√n over its steady-cruise pairs). τ is how far
  drives differ beyond their SEs. Without it a drive with many fixes outweighs
  the rest on an SE that says nothing about how drives differ: one at 10 Hz,
  SE 0.007 % and 1 % off, was most of the trend of ten (2026-12-31). A drive
  whose sidecar has no usable SE (missing, not a number, not finite, not > 0) is
  refused by name (``no_usable_se``) and listed under ``refused_drives``: it is
  not trended and never given an equal weight in its place.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from src.analysis.rolling_circumference import METHOD_VERSION
from src.storage.session_products import read_rolling_circumference
from src.storage.sessions import is_session_dir_name, session_started_at
from src.vehicle.vehicle_ledger import VehicleEvent, VehicleLedgerStore

#: Drives the "current" circumference is the weighted mean of.
CURRENT_DRIVES = 10
#: A gauge reading is tied to the drives within this many days of it.
BASELINE_WINDOW_DAYS = 21
#: Fewest drives that fix a baseline circumference, and the most used (the
#: ones nearest the reading).
MIN_BASELINE_DRIVES = 3
BASELINE_DRIVES = 5
#: Fewest drives that measure how far drives differ from one another.
MIN_SCATTER_DRIVES = 5
#: Per-drive scatter used when too few drives exist to measure it (2026-09).
DEFAULT_DRIVE_SCATTER_PCT = 0.15
#: How the drives are combined, stated on the readout.
WEIGHTING = "inverse_variance"
#: Why a drive is left out of the trend when its sidecar carries no SE.
NO_USABLE_SE = "no_usable_se"


def tire_status(
    storage_path: Path,
    ledger: VehicleLedgerStore,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The tire-wear readout: drives, current circumference, estimated depth."""
    events = [e for e in ledger.records() if e.tires is not None]
    reset = _latest(events, ("rotated", "replaced"))
    series_start = reset.occurred_at if reset is not None else None
    found, refused, older = _drives(storage_path)
    drives = [d for d in found if series_start is None or d["date"] >= series_start]
    refused = [d for d in refused if series_start is None or d["date"] >= series_start]
    out: dict[str, Any] = {
        "method_version": METHOD_VERSION,
        "series_start": series_start.isoformat() if series_start else None,
        "series_reset_by": _event_ref(reset),
        "drives": [_drive_json(d) for d in drives],
        "refused_drives": [_refused_json(d) for d in refused],
        "current": None,
        "baseline": None,
        "estimate": None,
        "caveats": [],
    }
    older = [d for d in older if series_start is None or d >= series_start]
    if older:
        out["caveats"].append(
            f"{len(older)} drive(s) measured by an older method are left out: measure them "
            "again with scripts/backfill_rolling_circumference.py, parked"
        )
    for receiver, delays in _mixed_delays(drives).items():
        out["caveats"].append(
            f"drives on GPS receiver {receiver} were measured at different delays "
            f"({', '.join(f'{d:g}' for d in delays)} s): its declaration changed, so run "
            "scripts/backfill_rolling_circumference.py, parked"
        )
    contradicted = [d["session"] for d in drives if d["contradicts_delay"]]
    if contradicted:
        out["caveats"].append(
            f"{len(contradicted)} drive(s) fit a GPS delay far from the one declared for their "
            "receiver, so their circumference may be wrong: check gnss_receivers.yaml: "
            + ", ".join(contradicted)
        )
    if refused:
        out["caveats"].append(
            f"{len(refused)} drive(s) refused as {NO_USABLE_SE} (the sidecar carries no usable "
            "standard error, so the drive cannot be weighted): "
            + ", ".join(d["session"] for d in refused)
        )
    if not drives:
        out["caveats"].append("no drive since the series start has a steady-cruise measurement")
        return out
    scatter_pct = _scatter_pct(drives)
    between_pct = _between_drives_pct(drives)
    recent = drives[-CURRENT_DRIVES:]
    current = _weighted(recent, scatter_pct, between_pct)
    out["current"] = {
        "circumference_m": round(current.value_m, 5),
        "uncertainty_m": round(current.se_m, 5),
        "drives": len(recent),
        "effective_drives": round(current.effective_drives, 2),
        "weighting": WEIGHTING,
        "drive_scatter_pct": round(scatter_pct, 3),
        "between_drives_pct": round(between_pct, 3),
        "through": recent[-1]["date"].isoformat(),
    }
    measured = _latest(
        [e for e in events if series_start is None or e.occurred_at >= series_start],
        ("tread_measured",),
    )
    if measured is None:
        out["caveats"].append(
            "no gauge reading since the series start: record one on the vehicle ledger "
            "(tires: tread_measured) to turn the circumference into tread depth"
        )
        return out
    window = timedelta(days=BASELINE_WINDOW_DAYS)
    # The drives nearest the reading, not every drive in the window: a window
    # wide enough to find drives would otherwise also take in the wear since.
    near = sorted(
        (d for d in drives if abs(d["date"] - measured.occurred_at) <= window),
        key=lambda d: abs(d["started_at"].date() - measured.occurred_at),
    )[:BASELINE_DRIVES]
    assert measured.tires is not None and measured.tires.tread_depth_mm is not None
    baseline: dict[str, Any] = {
        "tread_depth_mm": measured.tires.tread_depth_mm,
        "measured_on": measured.occurred_at.isoformat(),
        "event": _event_ref(measured),
        "drives": len(near),
    }
    out["baseline"] = baseline
    if len(near) < MIN_BASELINE_DRIVES:
        baseline["status"] = "pending"
        out["caveats"].append(
            f"the gauge reading has {len(near)} measured drive(s) within "
            f"{BASELINE_WINDOW_DAYS} days; {MIN_BASELINE_DRIVES} fix its circumference"
        )
        return out
    base = _weighted(near, scatter_pct, between_pct)
    base_m, base_se_m = base.value_m, base.se_m
    baseline.update({"status": "fixed", "circumference_m": round(base_m, 5)})
    # Wear is read only from drives after the reading. The latest drives
    # overall can be the very drives that fixed the baseline, and their
    # difference is two noisy medians of one tire, not wear (2026-10-04: a
    # reading taken 13 days after the last drive showed 0.23 mm "worn").
    since = [d for d in drives if d["date"] > measured.occurred_at][-CURRENT_DRIVES:]
    as_of = (now or datetime.now(UTC)).date().isoformat()
    if not since:
        out["estimate"] = {
            "tread_depth_mm": measured.tires.tread_depth_mm,
            "worn_since_baseline_mm": 0.0,
            "uncertainty_mm": 0.0,
            "drives_since_reading": 0,
            "as_of": as_of,
        }
        out["caveats"].append(
            "no measured drive since the gauge reading yet: the estimate is the reading itself"
        )
    else:
        after = _weighted(since, scatter_pct, between_pct)
        since_m, since_se_m = after.value_m, after.se_m
        worn_mm = (base_m - since_m) / (2.0 * math.pi) * 1000.0
        worn_se_mm = math.hypot(base_se_m, since_se_m) / (2.0 * math.pi) * 1000.0
        out["estimate"] = {
            "tread_depth_mm": round(measured.tires.tread_depth_mm - worn_mm, 2),
            "worn_since_baseline_mm": round(worn_mm, 2),
            "uncertainty_mm": round(worn_se_mm, 2),
            "drives_since_reading": len(since),
            "as_of": as_of,
        }
    pressure = [
        e
        for e in events
        if e.tires is not None
        and e.tires.action == "pressure_changed"
        and e.occurred_at > measured.occurred_at
    ]
    if pressure:
        out["caveats"].append(
            f"tire pressure changed {len(pressure)} time(s) since the gauge reading: "
            "~6 psi moves the circumference as much as ~0.8 mm of tread"
        )
    return out


def _drives(
    storage_path: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[date]]:
    """Every session's tire measurement, oldest first; the measured drives
    refused for want of a usable SE (:data:`NO_USABLE_SE`), oldest first; and
    the dates of the drives another method version measured."""
    found: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    older: list[date] = []
    if not storage_path.is_dir():
        return found, refused, older
    for session_dir in storage_path.iterdir():
        if not session_dir.is_dir() or not is_session_dir_name(session_dir.name):
            continue
        block = read_rolling_circumference(session_dir)
        if not isinstance(block, dict) or not block.get("available"):
            continue
        started = session_started_at(session_dir.name)
        if started is None or not isinstance(block.get("median_m"), (int, float)):
            continue
        if block.get("method_version") != METHOD_VERSION:
            older.append(started.date())
            continue
        drive: dict[str, Any] = {
            "session": session_dir.name,
            "started_at": started,
            "date": started.date(),
            "median_m": float(block["median_m"]),
            "n_pairs": int(block.get("n_pairs") or 0),
            "se_pct": block.get("se_pct"),
            "gps_receiver": block.get("gps_receiver"),
            "gps_delay_s": block.get("gps_delay_s"),
            "contradicts_delay": bool(
                (block.get("gps_delay_fit") or {}).get("contradicts_declared")
            ),
        }
        se_m = _se_m(drive["median_m"], drive["se_pct"])
        if se_m is None:
            refused.append({**drive, "reason": NO_USABLE_SE})
            continue
        drive["se_m"] = se_m
        found.append(drive)
    return sorted(found, key=_started), sorted(refused, key=_started), older


def _mixed_delays(drives: list[dict[str, Any]]) -> dict[str, list[float]]:
    """Receivers whose drives did not all have the same delay taken off: one
    receiver has one, so some were measured before its declaration changed."""
    seen: dict[str, set[float]] = {}
    for drive in drives:
        if drive["gps_receiver"] is not None:
            seen.setdefault(drive["gps_receiver"], set()).add(drive["gps_delay_s"])
    return {receiver: sorted(delays) for receiver, delays in seen.items() if len(delays) > 1}


def _started(drive: dict[str, Any]) -> datetime:
    started: datetime = drive["started_at"]
    return started


def _se_m(median_m: float, se_pct: object) -> float | None:
    """A drive's standard error in metres from its sidecar's ``se_pct`` (the
    standard error of its median, % of the median); ``None`` when there is no
    usable one: a weight of 1/SE² needs a finite SE above zero."""
    if isinstance(se_pct, bool) or not isinstance(se_pct, (int, float)):
        return None
    if not math.isfinite(se_pct) or se_pct <= 0.0 or not math.isfinite(median_m):
        return None
    return median_m * float(se_pct) / 100.0


@dataclass(frozen=True)
class _Weighted:
    """An inverse-variance combination of drives."""

    value_m: float
    se_m: float
    #: Kish's effective number of drives, (Σw)²/Σw²: n when weights are equal,
    #: toward 1 when one drive dominates.
    effective_drives: float


def _weighted(drives: list[dict[str, Any]], scatter_pct: float, between_pct: float) -> _Weighted:
    """The circumference of ``drives`` weighted by 1/(SE² + τ²) (D03.35 b), τ being
    ``between_pct`` of it, and its uncertainty. Every drive here carries a
    usable SE (``_drives`` refuses the rest by name); a drive without one cannot
    reach this function, so none is ever weighted equally in its place.

    The uncertainty is the larger of two: the weights' own, 1/√Σw, and the
    drive-to-drive scatter over the effective number of drives, which is what
    the trend used before weighting."""
    values = np.asarray([d["median_m"] for d in drives], dtype=float)
    se_m = np.asarray([d["se_m"] for d in drives], dtype=float)
    weights = 1.0 / (np.square(se_m) + np.square(values * between_pct / 100.0))
    total = float(weights.sum())
    value = float((weights * values).sum() / total)
    n_eff = total * total / float(np.square(weights).sum())
    within = 1.0 / math.sqrt(total)
    between = value * scatter_pct / 100.0 / math.sqrt(n_eff)
    return _Weighted(value_m=value, se_m=max(within, between), effective_drives=n_eff)


def _scatter_pct(drives: list[dict[str, Any]]) -> float:
    """Drive-to-drive σ of the medians, % (the measured floor when too few)."""
    values = np.asarray([d["median_m"] for d in drives], dtype=float)
    if len(values) < MIN_SCATTER_DRIVES:
        return DEFAULT_DRIVE_SCATTER_PCT
    return max(float(values.std(ddof=1) / np.median(values) * 100.0), 0.01)


def _between_drives_pct(drives: list[dict[str, Any]]) -> float:
    """How far drives differ beyond their own standard errors (τ), % of the
    circumference; the default when too few drives exist to say.

    The τ at which their weighted squares about the weighted mean come to n − 1
    (Paule and Mandel's estimate): 0 when the SEs explain the differences taken
    together. One precise drive among noisy ones can then still lead (nine at an
    SE of 0.3 % and one at 0.007 %, 0.3 % off, give 0); at the stored drives'
    SEs that takes an offset of about 0.1 % or less."""
    if len(drives) < MIN_SCATTER_DRIVES:
        return DEFAULT_DRIVE_SCATTER_PCT
    values = np.asarray([d["median_m"] for d in drives], dtype=float)
    variances = np.square(np.asarray([d["se_m"] for d in drives], dtype=float))

    def excess(tau: float) -> float:
        weights = 1.0 / (variances + tau * tau)
        mean = float((weights * values).sum() / weights.sum())
        return float((weights * np.square(values - mean)).sum()) - (len(values) - 1)

    if excess(0.0) <= 0.0:
        return 0.0
    # The spread itself is always enough; excess() falls as τ grows.
    low, high = 0.0, float(np.ptp(values)) * math.sqrt(len(values))
    for _ in range(60):
        middle = (low + high) / 2.0
        low, high = (middle, high) if excess(middle) > 0.0 else (low, middle)
    return high / float(np.median(values)) * 100.0


def _latest(events: list[VehicleEvent], actions: tuple[str, ...]) -> VehicleEvent | None:
    chosen = [e for e in events if e.tires is not None and e.tires.action in actions]
    return max(chosen, key=lambda e: (e.occurred_at, e.recorded_at)) if chosen else None


def _event_ref(event: VehicleEvent | None) -> dict[str, Any] | None:
    if event is None or event.tires is None:
        return None
    return {
        "id": event.id,
        "occurred_at": event.occurred_at.isoformat(),
        "title": event.title,
        "action": event.tires.action,
    }


def _drive_json(drive: dict[str, Any]) -> dict[str, Any]:
    return {
        "session": drive["session"],
        "started_at": drive["started_at"].isoformat(),
        "circumference_m": drive["median_m"],
        "n_pairs": drive["n_pairs"],
        "se_pct": drive["se_pct"],
    }


def _refused_json(drive: dict[str, Any]) -> dict[str, Any]:
    return {
        "session": drive["session"],
        "started_at": drive["started_at"].isoformat(),
        "circumference_m": drive["median_m"],
        "reason": drive["reason"],
        "se_pct": drive["se_pct"],
    }


__all__ = ["tire_status"]
