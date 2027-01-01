"""Calibration history and RAM-address evidence for the control plane."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field

from src.atomic_write import atomic_write_text
from src.collection import tuning_profile
from src.config import CanaryConfig
from src.decode.dids import DidMap, MemoryChannel, load_did_map
from src.decode.memory_relations import is_memory_checkable, memory_checks
from src.file_memo import StampedCache, file_stamp
from src.strict_model import StrictModel
from src.vehicle.profiles import (
    active_registry,
    active_registry_path,
    active_registry_sources,
    legacy_operational_dir,
    operational_dir,
    operational_file,
    operational_registry_path,
    profile_dir,
    source_registry_path,
    unadopted_legacy_calibration,
)
from src.vehicle.tune_revisions import (
    RegistryConflictError,
    TuneRevision,
    TuneRevisionRegistry,
    calibration_matches,
)


class MemoryStamp(StrictModel):
    """One RAM channel checked on this vehicle, on top of what the repo's catalog says."""

    revision: str = Field(min_length=1)
    #: Set when the channel was stamped without a check of its own.
    carried_reason: str | None = None
    #: Where the channel was when it was checked. A stamp for another address is dropped.
    address: int


class _MemoryStamps(StrictModel):
    channels: dict[str, MemoryStamp] = Field(default_factory=dict)


def memory_stamps_path(config: CanaryConfig) -> Path:
    return operational_dir(config) / "memory_stamps.json"


def _read_memory_stamps(config: CanaryConfig) -> dict[str, MemoryStamp]:
    path = memory_stamps_path(config)
    if not path.exists():
        return {}
    return _MemoryStamps.model_validate_json(path.read_text()).channels


def memory_catalog(config: CanaryConfig, source: Path) -> DidMap:
    """The repo's catalog with this vehicle's own verification stamps.

    Only the stamps are stored. Until 2027-01-01 the first verify copied the whole
    ``dids.yaml`` beside them, and nothing the repo added or corrected later reached the
    check: the truck's copy had 70 of 140 channels, and the bench's did not name the
    session its ECM reads RAM in (W12.E5). A ``dids.yaml`` left there is not read.
    """
    did_map = load_did_map(source)
    stamps = _read_memory_stamps(config)
    if not stamps:
        return did_map
    windows: dict[str, list[MemoryChannel]] = {}
    for channel in did_map.memory:
        windows.setdefault(channel.window or f"\x00{channel.name}", []).append(channel)
    stamped: dict[str, MemoryStamp] = {}
    for members in windows.values():
        own = {
            m.name: stamps[m.name]
            for m in members
            if m.name in stamps and stamps[m.name].address == m.address
        }
        # One reply cannot be valid under two calibrations: a window the repo has since
        # added a channel to, or moved, goes back to the repo's stamps whole.
        if len(own) == len(members) and len({stamp.revision for stamp in own.values()}) == 1:
            stamped |= own
    return did_map.model_copy(
        update={
            "memory": [
                channel.model_copy(
                    update={
                        "verified_tune_revision": stamped[channel.name].revision,
                        "revision_carried_reason": stamped[channel.name].carried_reason,
                    }
                )
                if channel.name in stamped
                else channel
                for channel in did_map.memory
            ]
        }
    )


def record_memory_stamps(
    config: CanaryConfig, source: Path, stamps: dict[str, str | None], revision: str
) -> int:
    """Store ``stamps`` (channel -> carry reason) as ``revision``; how many it changed."""
    before = {channel.name: channel for channel in memory_catalog(config, source).memory}
    merged = _read_memory_stamps(config) | {
        name: MemoryStamp(revision=revision, carried_reason=carried, address=before[name].address)
        for name, carried in stamps.items()
    }
    atomic_write_text(
        memory_stamps_path(config),
        _MemoryStamps(channels=merged).model_dump_json(indent=2) + "\n",
        mkdir=True,
    )
    after = memory_catalog(config, source).memory
    return sum(channel != before[channel.name] for channel in after)


def calibration_status(config: CanaryConfig) -> dict[str, Any]:
    """The running-calibration facts ``/status`` and ``/control/calibration`` share.

    One function, so the two cannot disagree about whether the ECU matches
    the flash history. The registry is re-read each call: an appended flash
    or a pulled registry edit shows up without a restart.
    """
    conflict: str | None = None
    try:
        registry = active_registry(config)
    except RegistryConflictError as exc:
        # R05.17: the two registries disagree about one flash. Which revision
        # is running is then unknown; say so on /status rather than failing it.
        registry, conflict = None, str(exc)
    newest = None if registry is None else registry.at(datetime.now(UTC))
    ecu = tuning_profile.calibration_snapshot()
    calibration_id = ecu["ecu_calibration_id"]
    registry_id = None if newest is None else newest.calibration_id
    matches = calibration_matches(calibration_id, registry_id)
    running, identified_by, tune_reason = _running_tune(registry, newest, ecu["ecu_fingerprint"])
    if tune_reason is not None and running is None:
        matches = False
    changed = bool(ecu["ecu_calibration_changed"])
    reason: str | None = None
    if conflict is not None:
        reason = f"flash history refused: {conflict}"
    elif tune_reason is not None:
        reason = tune_reason
    elif matches is False:
        reason = (
            f"ECU reports {calibration_id}, flash history's running revision "
            f"{newest.revision if newest is not None else '?'} records {registry_id}"
        )
    elif changed:
        reason = "ECU calibration id changed during this daemon lifetime"
    return {
        "running_revision": None if running is None else running.revision,
        # ``ecu``: its own flash named the tune. ``flash_history``: the newest
        # recorded flash, assumed because the ECU's bytes were not compared.
        "running_revision_from": identified_by,
        "ecu_fingerprint": ecu["ecu_fingerprint"],
        "registry_calibration_id": registry_id,
        "ecu_calibration_id": calibration_id,
        "ecu_calibration_read_at": ecu["ecu_calibration_read_at"],
        "calibration_matches_registry": matches,
        "calibration_changed": changed,
        # W02.3: a reflash the registry has not heard about, or one seen
        # happen underneath the running daemon. Loud by design.
        "calibration_alert": reason is not None,
        "calibration_alert_reason": reason,
        # R05.15: the pre-R05.15 shared calibration directory exists but no
        # profile owns it, so its flashes / verified RAM catalog are not read.
        "legacy_calibration_unadopted": unadopted_legacy_calibration(config),
    }


def _running_tune(
    registry: TuneRevisionRegistry | None, newest: TuneRevision | None, fingerprint: str | None
) -> tuple[TuneRevision | None, str, str | None]:
    """``(running, how it is known, alert)``.

    Every tune of one base reports the same calibration id, so until the ECU's
    fingerprint was read a flash nobody had recorded yet kept the previous
    tune's name, with ``calibration_matches_registry`` true (2026-12-28: 28 h).
    Judged only against a newest flash that records its own fingerprint: with
    none, "no match" says nothing about the ECU.
    """
    if registry is None or newest is None or newest.fingerprint is None or fingerprint is None:
        return newest, "flash_history", None
    if newest.fingerprint == fingerprint:
        return newest, "ecu", None
    known = registry.match_fingerprint(fingerprint)
    if known is not None:
        return (
            known,
            "ecu",
            f"the ECU runs {known.revision}, but the newest recorded flash is "
            f"{newest.revision}: record the flash back to it",
        )
    return (
        None,
        "ecu",
        f"the ECU runs a tune this flash history does not have (fingerprint {fingerprint}); "
        f"its newest is {newest.revision}. Update CANary if the flash is already recorded, "
        "or record it",
    )


def calibration_payload(config: CanaryConfig) -> dict[str, Any]:
    try:
        registry = active_registry(config)
    except RegistryConflictError:
        registry = None  # calibration_status names the conflict as the alert
    return {
        **calibration_status(config),
        "history": []
        if registry is None
        else [revision.model_dump(mode="json") for revision in reversed(registry.revisions)],
        "storage": str(operational_registry_path(config)),
    }


def memory_channel_state(
    channel: MemoryChannel, running_revision: str | None, *, checkable: bool
) -> str:
    """``checkable`` is :func:`is_memory_checkable` against the whole catalog:
    a relation declared on another channel can be this one's only check."""
    if channel.revision_carried_reason:
        return "carried"
    if not checkable:
        return "unverifiable"
    if running_revision is not None and channel.verified_tune_revision == running_revision:
        return "verified"
    return "checked earlier"


def memory_channels_payload(config: CanaryConfig, source: Path) -> dict[str, Any]:
    did_map = memory_catalog(config, source)
    try:
        registry = active_registry(config)
    except RegistryConflictError:
        registry = None  # calibration_status names the conflict as the alert
    running = None if registry is None else registry.at(datetime.now(UTC))
    revision = None if running is None else running.revision
    channels = []
    for channel in did_map.memory:
        channels.append(
            {
                "name": channel.name,
                "address": f"0x{channel.address:08X}",
                "window": channel.window,
                "unit": channel.unit,
                "verified_tune_revision": channel.verified_tune_revision,
                "revision_carried_reason": channel.revision_carried_reason,
                "known_answer": None
                if channel.known_answer is None
                else channel.known_answer.model_dump(mode="json"),
                # Every relation that reads this channel, wherever declared.
                "relations": [
                    {"owner": owner.name, **relation.model_dump(mode="json")}
                    for owner, relation in memory_checks(channel, did_map.memory)
                ],
                "state": memory_channel_state(
                    channel, revision, checkable=is_memory_checkable(channel, did_map.memory)
                ),
            }
        )
    return {"running_revision": revision, "channels": channels, "count": len(channels)}


def append_flash(config: CanaryConfig, revision: TuneRevision) -> TuneRevisionRegistry:
    # Start from what readers see now (R05.17): the operational copy — this
    # vehicle's own, or the legacy shared one it owns (R05.15) — merged with
    # the tracked registry, so a revision hand-added to the tracked file is
    # both a duplicate here and written through, not orphaned.
    destination = operational_registry_path(config)
    registry = active_registry(config) or TuneRevisionRegistry()
    if any(item.revision == revision.revision for item in registry.revisions):
        raise ValueError(f"revision {revision.revision!r} already exists")
    updated = TuneRevisionRegistry(
        revisions=[*registry.revisions, revision], reference_images=registry.reference_images
    )
    atomic_write_text(
        destination,
        yaml.safe_dump(updated.model_dump(mode="json"), sort_keys=False),
        mkdir=True,
    )
    tuning_profile.configure_running_tune_revision(
        revision.revision, calibration_id=revision.calibration_id
    )
    return updated


def last_verify_path(config: CanaryConfig) -> Path:
    return operational_dir(config) / "memory_verify.json"


def record_verify_results(config: CanaryConfig, verdicts: dict[str, str]) -> None:
    """Persist the last known-answer outcome per channel (``pass``/``fail``/...).

    Merged over the previous record, so verifying one window does not turn
    every other channel back into "never ran".
    """
    previous = _read_verify_results(config)  # includes an adopted legacy record
    stamp = datetime.now(UTC).isoformat()
    merged = {**previous, **{name: {"outcome": out, "at": stamp} for name, out in verdicts.items()}}
    atomic_write_text(last_verify_path(config), json.dumps(merged, indent=2), mkdir=True)


def _read_verify_results(config: CanaryConfig) -> dict[str, dict[str, str]]:
    path = operational_file(config, "memory_verify.json")
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(name): entry
        for name, entry in data.items()
        if isinstance(entry, dict) and isinstance(entry.get("outcome"), str)
    }


#: :func:`memory_verify_summary` per ``(catalog, verify record)`` pair, valid while
#: both files keep their ``(path, mtime_ns, size)`` (R29.9). ``/status`` reads it on
#: every poll, and the count asks "is this channel checkable" of every channel
#: against every relation in the catalog.
_verify_summary_cache: StampedCache[dict[str, int]] = StampedCache()


def memory_verify_summary(config: CanaryConfig, source: Path) -> dict[str, int]:
    """Catalogued channels by their last known-answer verify: passed/failed/never ran.

    ``unverifiable`` channels either have no check (no DID known answer and
    no relation reads them) or last verified ``unverifiable`` (a relation
    held without discriminating, or the bus refused the read). They count as
    neither passed nor failed, and are reported on their own so "never ran"
    means exactly that.

    Recomputed when the catalog or the verify record is added, removed or
    rewritten (:class:`src.file_memo.StampedCache`), so a verify that just
    finished shows on the next call. The result is a copy.
    """
    verify_path = operational_file(config, "memory_verify.json")

    def count() -> dict[str, int]:
        did_map = load_did_map(source)
        results = _read_verify_results(config)
        counts = {"total": 0, "passed": 0, "failed": 0, "unverifiable": 0, "never_ran": 0}
        for channel in did_map.memory:
            counts["total"] += 1
            outcome = results.get(channel.name, {}).get("outcome")
            if outcome == "pass":
                counts["passed"] += 1
            elif outcome == "fail":
                counts["failed"] += 1
            elif outcome == "unverifiable" or not is_memory_checkable(channel, did_map.memory):
                counts["unverifiable"] += 1
            else:
                counts["never_ran"] += 1
        return counts

    # A catalog that does not exist or parse still raises, as it did: ``count``
    # raises and a failure is never cached.
    return dict(
        _verify_summary_cache.get(
            (str(source), str(verify_path)),
            [file_stamp(source), None if verify_path is None else file_stamp(verify_path)],
            count,
        )
    )


__all__ = [
    "MemoryStamp",
    "active_registry",
    "active_registry_path",
    "active_registry_sources",
    "append_flash",
    "calibration_payload",
    "calibration_status",
    "last_verify_path",
    "legacy_operational_dir",
    "memory_verify_summary",
    "record_memory_stamps",
    "record_verify_results",
    "memory_channel_state",
    "memory_catalog",
    "memory_channels_payload",
    "memory_stamps_path",
    "operational_dir",
    "operational_file",
    "operational_registry_path",
    "profile_dir",
    "source_registry_path",
    "unadopted_legacy_calibration",
]
