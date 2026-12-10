import { useCallback, useMemo, useState } from "react";

import { approveTrainingRun, getTrainingRuns } from "../api/http";
import { submitJob } from "../api/jobs";
import { Notice } from "../components/Notice";
import { MetricTile } from "../components/MetricTile";
import { Panel } from "../components/Panel";
import { ResourceGate } from "../components/ResourceGate";
import { fraction, type Extent } from "../lib/framePlot";
import { TRAINING_JOB_KINDS } from "../lib/jobKinds";
import { Sparkline } from "../components/Sparkline";
import { reloaded } from "../hooks/followUpRead";
import { companionAccess, type CompanionSettings } from "../hooks/useCompanionSettings";
import { describeError, useControlResource } from "../hooks/useControlResource";
import {
  type DistributionView,
  type KSweepPoint,
  type RunComparison,
  type RunQuality,
  type ValidationSlice,
  buildComparisons,
  comparisonText,
  comparisonTone,
  runQuality,
  threshold,
} from "../lib/trainingQuality";
import {
  buttonClass,
  cn,
  eyebrowClass,
  inputClass,
  placeholderClass,
  selectClass,
  type NoticeState,
} from "../styles";
import type { TrainingRun } from "../types";
import { formatNumber, formatPercent } from "../util/format";
import { numberArray } from "../util/json";
import { TOKEN_FIRST } from "../lib/tokenMessages";

interface TrainingPanelProps {
  token: string;
  companion: CompanionSettings;
}

const PUBLISH_STYLE: Record<string, string> = {
  active: "text-ok",
  published: "text-accent-2",
  unpublished: "text-fg-faint",
  rolled_back: "text-bad",
};

type TrainingTarget = "pi" | "local";

/** Training dashboard (Task 6.22): run history + model quality from the
 *  training-run ledger (Task 6.21). Loss curve, threshold band, held-out
 *  FP rate and publish status per run. */
export function TrainingPanel({ token, companion }: TrainingPanelProps) {
  const [target, setTarget] = useState<TrainingTarget>("local");
  const [jobKind, setJobKind] = useState("retrain_if");
  const [jobDays, setJobDays] = useState("14");
  const [useAllSessions, setUseAllSessions] = useState(false);
  const [device, setDevice] = useState("cpu");
  const [notice, setNotice] = useState<NoticeState | null>(null);
  const [busy, setBusy] = useState(false);
  const local = companionAccess(companion, token);
  const historyBase = target === "local" ? local.baseUrl : undefined;
  const historyToken = target === "local" ? local.token : token;
  const historyEnabled = target === "local" ? !local.sameOrigin || Boolean(token) : Boolean(token);
  const fetcher = useCallback(
    (signal: AbortSignal) => getTrainingRuns(historyToken, signal, historyBase),
    [historyBase, historyToken],
  );
  const { data, error, loading, refresh } = useControlResource(fetcher, {
    enabled: historyEnabled,
    intervalMs: 15000,
  });

  const startTraining = async () => {
    const base = target === "local" ? local.baseUrl : undefined;
    const jobToken = target === "local" ? local.token : token;
    if (target === "local" && local.sameOrigin && !token) {
      setNotice({ kind: "error", text: TOKEN_FIRST });
      return;
    }
    if (target === "pi" && !token) {
      setNotice({ kind: "error", text: TOKEN_FIRST });
      return;
    }
    const params: Record<string, unknown> = {};
    if (useAllSessions) {
      params.all = true;
    } else if (jobDays.trim()) {
      params.days = Number(jobDays);
    }
    if (jobKind.includes("lstm")) {
      params.device = device || "cpu";
    }
    setBusy(true);
    setNotice({ kind: "busy", text: "Submitting training job." });
    try {
      const response = await submitJob(jobToken, jobKind, params, base);
      setNotice({
        kind: "ok",
        text: `${response.job.kind} queued on ${target === "local" ? "laptop" : "Pi"}.`,
      });
      await reloaded(refresh());
    } catch (err) {
      setNotice({ kind: "error", text: describeError(err) });
    } finally {
      setBusy(false);
    }
  };

  // After an approval: the run list is re-read, and if that fails the panel
  // says so above the gate (a failed read turns the gate into its error text,
  // which would take the run's own card, and any message on it, with it).
  const reloadRuns = async (): Promise<void> => {
    try {
      await reloaded(refresh());
    } catch (err) {
      setNotice({ kind: "error", text: describeError(err) });
    }
  };

  // Newest first.
  const runs = [...(data?.runs ?? [])].reverse();
  const comparisons = useMemo(() => buildComparisons(data?.runs ?? []), [data]);

  return (
    <Panel title="Training" count={data ? `${data.count} runs` : undefined}>
      <div className="mb-3 grid grid-cols-[auto_1fr_auto_auto_auto] items-end gap-2 max-[1100px]:grid-cols-1">
        <label className="flex flex-col gap-1 text-body-sm text-fg-dim">
          Target
          <select
            className={selectClass}
            value={target}
            onChange={(event) => setTarget(event.target.value as TrainingTarget)}
          >
            <option value="local">Run on this laptop</option>
            <option value="pi">Run on Pi</option>
          </select>
        </label>
        {target === "local" ? (
          <label className="flex flex-col gap-1 text-body-sm text-fg-dim">
            Companion API (blank: this server)
            <input
              className={inputClass}
              value={companion.baseUrl}
              onChange={(event) => companion.setBaseUrl(event.target.value)}
              placeholder="blank: this server"
            />
          </label>
        ) : (
          <div className="min-h-9 text-body-sm text-fg-dim">
            {token ? "Pi control token present" : "Pi control token missing"}
          </div>
        )}
        <select
          className={selectClass}
          value={jobKind}
          onChange={(event) => setJobKind(event.target.value)}
        >
          {TRAINING_JOB_KINDS.map((kind) => (
            <option key={kind} value={kind}>
              {kind}
            </option>
          ))}
        </select>
        <input
          className={inputClass}
          value={jobDays}
          onChange={(event) => setJobDays(event.target.value)}
          disabled={useAllSessions}
          inputMode="numeric"
          placeholder="days"
        />
        <button className={buttonClass} type="button" onClick={startTraining} disabled={busy}>
          Start
        </button>
      </div>
      <div className="mb-3 flex flex-wrap items-center gap-3">
        <label className="flex min-h-9 flex-row items-center gap-2 text-body-sm text-fg-dim">
          <input
            type="checkbox"
            checked={useAllSessions}
            onChange={(event) => setUseAllSessions(event.target.checked)}
          />
          all sessions
        </label>
        {jobKind.includes("lstm") && (
          <label className="flex items-center gap-2 text-body-sm text-fg-dim">
            device
            <input
              className={cn(inputClass, "w-24")}
              value={device}
              onChange={(event) => setDevice(event.target.value)}
              placeholder="cpu"
            />
          </label>
        )}
      </div>
      {target === "local" && !local.sameOrigin && (
        <label className="mb-3 flex max-w-md flex-col gap-1 text-body-sm text-fg-dim">
          Local token
          <input
            className={inputClass}
            type="password"
            value={companion.token}
            onChange={(event) => companion.setToken(event.target.value)}
            placeholder="optional"
            autoComplete="off"
          />
        </label>
      )}
      <Notice notice={notice} className="mb-3" />
      <ResourceGate
        enabled={historyEnabled}
        tokenPurpose={
          target === "local" ? "read this server's training history" : "read Pi training history"
        }
        loading={loading}
        loadingMessage="loading runs…"
        error={error}
        data={data}
      >
        {() =>
          runs.length === 0 ? (
            <p className={placeholderClass}>No training runs recorded yet.</p>
          ) : (
            <div className="flex max-h-[34rem] flex-col gap-2 overflow-y-auto">
              {runs.map((run) => (
                <RunCard
                  key={run.run_id}
                  run={run}
                  comparison={comparisons.get(run.run_id) ?? null}
                  token={historyToken}
                  baseUrl={historyBase}
                  onApproved={reloadRuns}
                />
              ))}
            </div>
          )
        }
      </ResourceGate>
    </Panel>
  );
}

function RunCard({
  run,
  comparison,
  token,
  baseUrl,
  onApproved,
}: {
  run: TrainingRun;
  comparison: RunComparison | null;
  token: string;
  baseUrl: string | undefined;
  /** Re-reads the run list and reports a failure on the panel. */
  onApproved: () => Promise<void>;
}) {
  const [approving, setApproving] = useState(false);
  const loss = numberArray(run.metrics.loss_curve);
  const toggleApproval = async () => {
    setApproving(true);
    try {
      await approveTrainingRun(token, run.run_id, !run.approved, baseUrl);
      await onApproved();
    } finally {
      setApproving(false);
    }
  };
  const quality = runQuality(run);

  return (
    <div className="rounded-[8px] border border-border-soft bg-[linear-gradient(180deg,var(--color-elev-2),var(--color-elev))] p-2.5">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <b className="font-num text-lead">{run.run_id}</b>
        <div className="flex items-center gap-2">
          <button
            type="button"
            className={cn(
              "rounded-full border px-2 py-0.5 text-caption uppercase tracking-[0.08em]",
              run.approved
                ? "border-ok/40 text-ok"
                : "border-border-soft text-fg-faint hover:text-fg-dim",
            )}
            onClick={toggleApproval}
            disabled={approving}
            title="Task 6.36 — the operator's publish-worthiness decision"
          >
            {run.approved ? "approved" : "approve"}
          </button>
          <span
            className={cn(
              "text-small uppercase tracking-[0.08em]",
              PUBLISH_STYLE[run.publish_status] ?? "text-fg-dim",
            )}
          >
            {run.publish_status}
          </span>
        </div>
      </div>
      <div className="mt-1 flex flex-wrap gap-x-4 gap-y-0.5 text-body-sm text-fg-dim">
        <span>{run.model_type}</span>
        <span className={run.status === "failed" ? "text-bad" : "text-ok"}>{run.status}</span>
        {run.compute_target && <span title="compute target">{run.compute_target}</span>}
        <span>{run.input_sessions.length} sessions</span>
        <span>{run.feature_schema.length} features</span>
        {quality.fpRate !== null && (
          <span title="held-out false-positive rate">FP {(quality.fpRate * 100).toFixed(1)}%</span>
        )}
        {quality.alertsPerHour !== null && (
          <span>{quality.alertsPerHour.toFixed(2)} alerts/hr</span>
        )}
        {quality.meetsBudget !== null && (
          <span className={quality.meetsBudget ? "text-ok" : "text-warn"}>
            {quality.meetsBudget ? "budget ok" : "over budget"}
          </span>
        )}
        <time className="font-num">{run.created_at.slice(0, 19)}</time>
      </div>
      {quality.hasQuality && <RunQualityView quality={quality} comparison={comparison} />}
      {loss.length > 1 && (
        <div className="mt-2">
          <span className={eyebrowClass}>loss curve ({loss.length} epochs)</span>
          <Sparkline values={loss} width={420} height={56} stroke="accent-2" />
        </div>
      )}
      {threshold(run) !== null && (
        <div className="mt-1 text-small text-fg-dim">
          calibrated threshold: <b className="font-num text-fg">{threshold(run)?.toFixed(4)}</b>
        </div>
      )}
    </div>
  );
}

function RunQualityView({
  quality,
  comparison,
}: {
  quality: RunQuality;
  comparison: RunComparison | null;
}) {
  return (
    <div className="mt-3 flex flex-col gap-2">
      <div className="grid grid-cols-5 gap-2 max-[1200px]:grid-cols-2 max-[700px]:grid-cols-1">
        <MetricTile size="sm" label="FP" value={formatPercent(quality.fpRate)} />
        <MetricTile
          size="sm"
          label="alerts/hr"
          value={quality.alertsPerHour === null ? "-" : quality.alertsPerHour.toFixed(2)}
          tone={(quality.alertsPerHour ?? 0) > 1 ? "warn" : "ok"}
        />
        <MetricTile size="sm" label="precision" value={formatPercent(quality.precision)} />
        <MetricTile size="sm" label="recall" value={formatPercent(quality.recall)} />
        <MetricTile
          size="sm"
          label="delta"
          value={comparisonText(comparison)}
          tone={comparisonTone(comparison)}
        />
      </div>
      {quality.scoreDistribution && (
        <ScoreDistributionStrip
          distribution={quality.scoreDistribution}
          threshold={quality.threshold}
        />
      )}
      {quality.kSweep.length > 0 && <KSweepStrip points={quality.kSweep} />}
      {quality.slices.length > 0 && <ValidationSlices rows={quality.slices} />}
    </div>
  );
}

function ScoreDistributionStrip({
  distribution,
  threshold,
}: {
  distribution: DistributionView;
  threshold: number | null;
}) {
  const range: Extent = [distribution.min, distribution.max];
  const pct = (value: number | null) =>
    value === null ? null : Math.max(0, Math.min(100, fraction(value, range) * 100));
  const median = pct(distribution.median);
  const p95 = pct(distribution.p95);
  const thresh = pct(threshold ?? distribution.threshold);

  return (
    <div className="rounded-[8px] border border-border-soft bg-black/20 p-2">
      <div className={cn(eyebrowClass, "mb-2 flex flex-wrap items-center justify-between gap-2")}>
        <span>score distribution</span>
        <span className="font-num normal-case tracking-normal text-fg-dim">
          {formatNumber(distribution.min)} - {formatNumber(distribution.max)}
        </span>
      </div>
      <div className="relative h-7 rounded-full bg-elev-3">
        {median !== null && <Marker left={median} label="median" className="bg-accent-2" />}
        {p95 !== null && <Marker left={p95} label="p95" className="bg-warn" />}
        {thresh !== null && <Marker left={thresh} label="threshold" className="bg-bad" />}
      </div>
    </div>
  );
}

function Marker({ left, label, className }: { left: number; label: string; className: string }) {
  return (
    <span
      className={cn("absolute top-1 h-5 w-1 rounded-full", className)}
      style={{ left: `calc(${left}% - 2px)` }}
      title={label}
    />
  );
}

function KSweepStrip({ points }: { points: KSweepPoint[] }) {
  return (
    <div className="flex flex-wrap gap-1.5">
      {points.slice(0, 8).map((point) => (
        <span
          key={point.k}
          className={cn(
            "rounded-full border px-2 py-0.5 font-num text-caption tabular-nums",
            point.meetsBudget ? "border-ok/40 text-ok" : "border-warn/40 text-warn",
          )}
          title={`${point.alertsPerHour.toFixed(2)} alerts/hr`}
        >
          k{formatNumber(point.k)} {point.alertsPerHour.toFixed(2)}/hr
        </span>
      ))}
    </div>
  );
}

function ValidationSlices({ rows }: { rows: ValidationSlice[] }) {
  return (
    <div className="grid grid-cols-2 gap-1.5 max-[900px]:grid-cols-1">
      {rows.slice(0, 6).map((row) => (
        <div
          key={row.label}
          className="grid grid-cols-[minmax(5rem,1fr)_repeat(3,4rem)] gap-2 rounded-[6px] bg-black/20 px-2 py-1 text-caption"
        >
          <span className="truncate text-fg-dim" title={row.label}>
            {row.label}
          </span>
          <span className="font-num text-fg">P {formatPercent(row.precision)}</span>
          <span className="font-num text-fg">R {formatPercent(row.recall)}</span>
          <span className="font-num text-fg">F1 {formatPercent(row.f1)}</span>
        </div>
      ))}
    </div>
  );
}
