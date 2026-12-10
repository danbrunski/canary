"""One drive's plausibility evaluation (A05.8), the body of
``scripts/evaluate_plausibility.py``.

:func:`evaluate_drive` scores a drive's *arrived* samples clean, then with each
plumbing fault (the 2026-09-20 benchmark's kinds) on the named channels, then
with A02.6's realistic faults swept over severity, grading every injection
with :mod:`src.plausibility.benchmark`'s shared pieces. The script builds the
:class:`PlausibilityJob` list from its flags, runs them (in a process pool),
and summarises; this was its ``run_job`` until R27.9 moved it here, beside the
benchmark it grades with.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.plausibility.benchmark import (
    BenchmarkContext,
    evaluate_stream,
    fault_hits,
    grade_hits,
    load_benchmark_stream,
    restrict_to_groups,
)
from src.plausibility.evaluator import EvidenceRecord, PlausibilityEvaluator
from src.plausibility.offline import (
    SessionStream,
    inject_plumbing_fault,
    inject_realistic_samples,
    run_evaluator,
)
from src.storage.sessions import session_started_at


@dataclass(frozen=True)
class PlausibilityJob:
    session: str
    clean: bool
    fault_channels: tuple[str, ...]
    fault_kinds: tuple[str, ...]
    n_injections: int
    seed: int
    realistic: bool
    realistic_reps: int
    window_seconds: float
    lead_seconds: float
    grace_seconds: float
    cache_dir: str | None


def record_brief(record: EvidenceRecord) -> dict[str, Any]:
    return {
        "state": record.state,
        "channel": record.channel,
        "check": record.check,
        "mode": record.operating_mode,
        "detected_at": record.detected_at,
        "text": record.text,
    }


def context_frame(stream: SessionStream) -> pd.DataFrame:
    """1 Hz carried-forward frame for ``choose_fault_window``'s conditions."""
    from src.preprocessing.anomaly_injection import (
        FUEL_STATUS_CHANNEL,
        MAF_CHANNEL,
        RPM_CHANNEL,
        SPEED_CHANNEL,
    )

    wanted = {
        RPM_CHANNEL,
        SPEED_CHANNEL,
        FUEL_STATUS_CHANNEL,
        MAF_CHANNEL,
        "obd:COOLANT_TEMP",
        "obd:O2_WR_LAMBDA_S1",
    }
    part = stream.samples.loc[stream.samples["channel"].isin(wanted)]
    if part.empty:
        return pd.DataFrame({"timestamp": pd.to_datetime([], utc=True)})
    second = np.floor(part["t"].to_numpy())
    wide = part.assign(second=second).pivot_table(
        index="second", columns="channel", values="value", aggfunc="last"
    )
    grid = np.arange(wide.index.min(), wide.index.max() + 1.0)
    wide = wide.reindex(grid).ffill()
    wide = wide.reset_index(names="second")
    wide["timestamp"] = pd.to_datetime(wide["second"], unit="s", utc=True)
    return wide


def evaluate_drive(job: PlausibilityJob, context: BenchmarkContext) -> dict[str, Any]:
    """One drive's report row: the clean drive scored, then every plumbing
    fault on each named channel, then (``job.realistic``) every realistic
    fault over its severities. A drive that cannot be scored says which kind
    of empty it is (``withheld``: no telemetry or no numeric sample;
    ``skipped``: no observed channel has a check); a fault that changed no
    arrived sample is a ``no-op``, never a miss."""
    session = Path(job.session)
    started = session_started_at(session)
    out: dict[str, Any] = {
        "session": str(session),
        "name": session.name,
        "started_at": started.isoformat() if started else None,
    }
    try:
        stream = load_benchmark_stream(session, context, job.cache_dir)
    except FileNotFoundError as exc:
        out["result"] = "withheld"
        out["reason"] = f"no telemetry: {exc}"
        return out
    span = stream.span
    if span is None:
        out["result"] = "withheld"
        out["reason"] = "no numeric samples"
        return out
    out["span_seconds"] = round(span[1] - span[0], 1)
    out["samples"] = len(stream.samples)
    clean_evaluator = PlausibilityEvaluator(context.catalog, session=session.name)
    clean_records = run_evaluator(clean_evaluator, stream)
    coverage = clean_evaluator.coverage_summary()
    out["coverage"] = coverage
    out["modes"] = {
        str(k): int(v) for k, v in pd.Series(stream.modes).value_counts(dropna=False).items()
    }
    confirmed = [r for r in clean_records if r.state == "confirmed"]
    pending = [r for r in clean_records if r.state == "pending"]
    if coverage["observed_channels_checked"] == 0:
        out["result"] = "skipped"
        out["reason"] = "no observed channel has any check"
    else:
        out["result"] = "flagged" if confirmed else "scored_quiet"
    out["clean"] = {
        "pending": len(pending),
        "confirmed": len(confirmed),
        "confirmed_records": [record_brief(r) for r in confirmed],
        "pending_by_check": dict(
            pd.Series([r.check for r in pending], dtype=object).value_counts().items()
        ),
        "pending_records": [record_brief(r) for r in pending[:40]],
    }
    clean_keys: set[tuple[str, str, str]] = {
        (r.channel, r.check, r.detected_at) for r in clean_records
    }

    faults: list[dict[str, Any]] = []
    for channel in job.fault_channels:
        if not bool((stream.samples["channel"] == channel).any()):
            for kind in job.fault_kinds:
                faults.append(
                    {
                        "channel": channel,
                        "kind": kind,
                        "result": "no-op",
                        "reason": "channel not observed on this drive",
                    }
                )
            continue
        rng = np.random.default_rng(job.seed)
        subset = restrict_to_groups(stream, [channel])
        for kind in job.fault_kinds:
            for run in range(job.n_injections):
                faulted, injection = inject_plumbing_fault(
                    subset, channel=channel, kind=kind, rng=rng
                )
                row: dict[str, Any] = {
                    "channel": channel,
                    "kind": kind,
                    "run": run,
                    "start": injection.start,
                    "end": injection.end,
                    "changed_samples": injection.changed,
                    "parameter": injection.parameter,
                }
                if injection.changed == 0:
                    row["result"] = "no-op"
                    row["reason"] = "the injection changed no arrived sample"
                    faults.append(row)
                    continue
                records = evaluate_stream(faulted, context, session.name)
                hits = fault_hits(
                    records,
                    clean_keys,
                    channels=[channel],
                    start=injection.start,
                    end=injection.end + job.grace_seconds,
                )
                row.update(grade_hits(hits, injection.start))
                row["result"] = "graded"
                faults.append(row)
    out["plumbing"] = faults

    realistic: list[dict[str, Any]] = []
    if job.realistic:
        from src.preprocessing.anomaly_injection import REALISTIC_FAULTS, choose_fault_window

        frame = context_frame(stream)
        role_channels = [c for channels in context.roles.values() for c in channels]
        realistic_stream = restrict_to_groups(stream, [*role_channels, "obd:RPM"])
        for kind, spec in REALISTIC_FAULTS.items():
            for rep in range(job.realistic_reps):
                digest = hashlib.sha256(f"{job.seed}|{session.name}|{kind}|{rep}".encode())
                rng = np.random.default_rng(int(digest.hexdigest()[:8], 16))
                window = choose_fault_window(
                    frame,
                    kind=kind,
                    length_seconds=job.window_seconds,
                    lead_seconds=job.lead_seconds,
                    rng=rng,
                )
                if isinstance(window, str):
                    realistic.append(
                        {"kind": kind, "rep": rep, "result": "skipped", "reason": window}
                    )
                    continue
                start = window[0].timestamp()
                end = window[1].timestamp()
                for severity in spec.severities:
                    faulted, report = inject_realistic_samples(
                        realistic_stream,
                        kind=kind,
                        severity=severity,
                        start=start,
                        end=end,
                        roles=context.roles,
                        bindings=context.bindings,
                    )
                    row = {
                        "kind": kind,
                        "rep": rep,
                        "severity": severity,
                        "severity_unit": spec.severity_unit,
                        "perturbed": report["perturbed"],
                        "not_perturbed": report["not_perturbed"],
                        "changed_samples": report["changed_samples"],
                    }
                    if report["changed_samples"] == 0:
                        row["result"] = "no-op"
                        row["reason"] = "no role channel arrived in the window"
                        realistic.append(row)
                        continue
                    records = evaluate_stream(faulted, context, session.name)
                    hits = fault_hits(
                        records,
                        clean_keys,
                        channels=report["perturbed"],
                        start=start,
                        end=end + job.grace_seconds,
                    )
                    row.update(grade_hits(hits, start))
                    row["result"] = "graded"
                    realistic.append(row)
    out["realistic"] = realistic
    return out


__all__ = ["PlausibilityJob", "context_frame", "evaluate_drive", "record_brief"]
