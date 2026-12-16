import { useCallback, useEffect, useState } from "react";

import { getRomSimRun, getRomSimRuns, setRomSimRunAnnotation } from "../../../api/workbench";
import { describeError, useControlResource } from "../../../hooks/useControlResource";
import { useLatestRequest } from "../../../hooks/useGeneration";
import { contractNote, runStatusText, savedRunContext } from "../../../lib/romSavedRuns";
import { buttonClass, cn, inputClass } from "../../../styles";
import type {
  RomSimRun,
  RomSimRunAnnotation,
  RomSimRunList,
  RomSimRunRow,
} from "../../../types/romEditor";
import type { RomTableValues } from "../../../types/romLibrary";
import { downloadText } from "../../../util/browser";
import { formatDateTime } from "../../../util/time";
import { SimResults } from "./SimResults";

const STATUS_CLASS: Record<RomSimRunRow["status"], string> = {
  ok: "text-ok",
  refused: "text-warn",
  failed: "text-bad",
};

/** The saved runs of the base in view (W09.7): time, label, edit summary and
 *  status, newest first. Opening one shows its stored result below, read-only:
 *  nothing is recomputed. A run made under another simulator contract is listed
 *  and opened all the same, with a note. */
export function SavedRuns({
  token,
  sha,
  baseLabel,
  tables,
  settled,
}: {
  token: string;
  sha: string;
  baseLabel: string;
  tables: RomTableValues[];
  /** How many simulate requests have come back with an answer: the list is
   *  read again whenever it grows (each is a saved run). */
  settled: number;
}) {
  const list = useControlResource<RomSimRunList>(
    useCallback((signal: AbortSignal) => getRomSimRuns(token, sha, signal), [token, sha]),
    { enabled: Boolean(token), intervalMs: null },
  );
  const { refresh } = list;
  useEffect(() => {
    if (settled > 0) void refresh();
  }, [settled, refresh]);

  const [openedId, setOpenedId] = useState<string | null>(null);
  // The page keys this component by the base, so another base's runs are never
  // listed or open here.

  const runs = list.data?.runs ?? [];
  const current = list.data?.current_contract_sha256 ?? null;

  return (
    <div className="space-y-3">
      {list.error && (
        <p role="alert" className="text-sm text-bad">
          Could not read the saved runs: {list.error}
        </p>
      )}
      {list.data && runs.length === 0 && (
        <p className="text-sm text-fg-dim">
          No saved runs for this base yet. Every simulation that reaches the simulator is saved
          here, and kept.
        </p>
      )}
      {(list.data?.unreadable.length ?? 0) > 0 && (
        <p role="note" className="text-sm text-warn">
          {list.data?.unreadable.length} saved run(s) could not be read:{" "}
          {list.data?.unreadable.map((item) => item.run_id).join(", ")}.
        </p>
      )}
      {runs.length > 0 && (
        <ul
          aria-label="Saved runs"
          className="divide-y divide-border rounded-lg border border-border"
        >
          {runs.map((row) => (
            <li
              key={row.run_id}
              className={cn(
                "flex flex-wrap items-center gap-x-4 gap-y-1 p-2 text-sm",
                row.run_id === openedId && "bg-accent-2/10",
              )}
            >
              <time
                dateTime={row.created_utc}
                title={`${row.created_utc} (UTC)`}
                className="font-num text-xs"
              >
                {formatDateTime(row.created_utc, { style: "medium" })}
              </time>
              <span className="min-w-[10rem] font-semibold">
                {row.annotation.label ?? (
                  <span className="font-normal text-fg-faint">no label</span>
                )}
              </span>
              <span className="min-w-0 flex-1 text-fg-dim">{row.edit_summary}</span>
              <span className={cn("font-num text-xs", STATUS_CLASS[row.status])}>
                {runStatusText(row)}
              </span>
              {contractNote(row.contract_sha256, current)?.differs && (
                <span className="text-xs text-warn">other contract</span>
              )}
              <button
                type="button"
                className={buttonClass}
                aria-pressed={row.run_id === openedId}
                onClick={() => setOpenedId(row.run_id === openedId ? null : row.run_id)}
              >
                {row.run_id === openedId ? "Close" : "Open"}
              </button>
            </li>
          ))}
        </ul>
      )}
      {openedId !== null && (
        <OpenedRun
          key={openedId}
          token={token}
          runId={openedId}
          baseLabel={baseLabel}
          tables={tables}
          current={current}
          onAnnotated={refresh}
        />
      )}
    </div>
  );
}

/** One saved run, read from the daemon, shown read-only. */
function OpenedRun({
  token,
  runId,
  baseLabel,
  tables,
  current,
  onAnnotated,
}: {
  token: string;
  runId: string;
  baseLabel: string;
  tables: RomTableValues[];
  current: string | null;
  onAnnotated: () => void;
}) {
  const [run, setRun] = useState<RomSimRun | null>(null);
  const [error, setError] = useState<string | null>(null);
  const request = useLatestRequest();
  useEffect(() => {
    const { token: mine, signal } = request.start();
    getRomSimRun(token, runId, signal)
      .then((loaded) => {
        if (request.isCurrent(mine)) setRun(loaded);
      })
      .catch((err: unknown) => {
        if (request.isCurrent(mine)) setError(describeError(err));
      });
    return () => request.cancel();
  }, [token, runId, request]);

  if (error) {
    return (
      <p role="alert" className="text-sm text-bad">
        Could not open the saved run: {error}
      </p>
    );
  }
  if (!run) return <p className="text-sm text-fg-dim">Reading the saved run…</p>;
  const note = contractNote(run.contract_sha256, current);
  return (
    <section
      aria-label="Saved run"
      className="space-y-3 rounded-lg border border-border p-3"
      data-run-id={run.run_id}
    >
      <header className="space-y-1">
        <h3 className="text-base font-semibold">
          Saved run {formatDateTime(run.created_utc)}
          {run.annotation.label ? `: ${run.annotation.label}` : ""}
        </h3>
        <p role="note" className="text-sm text-fg-dim">
          Read-only: this is what the simulator said then, read back from the daemon. Nothing was
          recomputed.
        </p>
        <dl className="grid grid-cols-[max-content_minmax(0,1fr)] gap-x-3 gap-y-1 break-words text-xs">
          <dt className="text-fg-dim">run id</dt>
          <dd className="font-num">{run.run_id}</dd>
          <dt className="text-fg-dim">canary commit</dt>
          <dd className="font-num">{run.canary_commit ?? "not recorded (git could not say)"}</dd>
          <dt className="text-fg-dim">contract sha256</dt>
          <dd className="font-num">
            {run.contract_sha256 ?? "none: a refused or failed run does not carry one"}
          </dd>
          <dt className="text-fg-dim">status</dt>
          <dd>{runStatusText(run)}</dd>
        </dl>
        {note && (
          <p role="note" className={cn("text-sm", note.differs ? "text-warn" : "text-fg-dim")}>
            {note.text}
          </p>
        )}
      </header>
      <AnnotationEditor
        token={token}
        runId={run.run_id}
        annotation={run.annotation}
        onSaved={(annotation) => {
          setRun({ ...run, annotation });
          onAnnotated();
        }}
      />
      {run.status === "ok" ? (
        <SimResults
          result={run.response}
          run={savedRunContext(run, baseLabel, tables)}
          stale={false}
          tables={tables}
          onDownload={() =>
            downloadText(
              JSON.stringify(run.response),
              `sim-run-${run.run_id}.json`,
              "application/json",
            )
          }
        />
      ) : (
        <div role="alert" className="space-y-1 rounded-lg border border-bad/55 p-3 text-sm">
          <p className="font-semibold text-bad">
            {run.status === "refused" ? "The simulator refused" : "The simulation failed"}
            {run.response.reason ? `: ${run.response.reason}` : ""}
          </p>
          <p>{run.response.message}</p>
          {run.response.kind && (
            <p className="text-xs text-fg-faint">refusal class: {run.response.kind}</p>
          )}
        </div>
      )}
    </section>
  );
}

/** The run's label and note: the only part of a saved run that changes. */
function AnnotationEditor({
  token,
  runId,
  annotation,
  onSaved,
}: {
  token: string;
  runId: string;
  annotation: RomSimRunAnnotation;
  onSaved: (annotation: RomSimRunAnnotation) => void;
}) {
  const [label, setLabel] = useState(annotation.label ?? "");
  const [note, setNote] = useState(annotation.note ?? "");
  const [state, setState] = useState<{ kind: "idle" | "saving" | "saved" } | { error: string }>({
    kind: "idle",
  });
  const unchanged =
    label.trim() === (annotation.label ?? "") && note.trim() === (annotation.note ?? "");

  async function save() {
    setState({ kind: "saving" });
    try {
      const saved = await setRomSimRunAnnotation(token, runId, {
        label: label.trim() || null,
        note: note.trim() || null,
      });
      onSaved(saved.annotation);
      setState({ kind: "saved" });
    } catch (err) {
      setState({ error: describeError(err) });
    }
  }

  return (
    <form
      aria-label="Run label and note"
      className="flex flex-wrap items-end gap-3"
      onSubmit={(event) => {
        event.preventDefault();
        void save();
      }}
    >
      <label className="flex flex-col gap-1 text-sm" htmlFor={`label-${runId}`}>
        Label
        <input
          id={`label-${runId}`}
          className={cn(inputClass, "w-72")}
          type="text"
          maxLength={200}
          value={label}
          onChange={(event) => setLabel(event.target.value)}
        />
      </label>
      <label className="flex flex-col gap-1 text-sm" htmlFor={`note-${runId}`}>
        Note
        <input
          id={`note-${runId}`}
          className={cn(inputClass, "w-96 max-w-full")}
          type="text"
          maxLength={4000}
          value={note}
          onChange={(event) => setNote(event.target.value)}
        />
      </label>
      <button
        type="submit"
        className={buttonClass}
        disabled={unchanged || ("kind" in state && state.kind === "saving")}
      >
        Save label and note
      </button>
      {"error" in state && (
        <span role="alert" className="text-sm text-bad">
          {state.error}
        </span>
      )}
      {"kind" in state && state.kind === "saved" && unchanged && (
        <span role="status" className="text-sm text-fg-dim">
          Saved.
        </span>
      )}
    </form>
  );
}
